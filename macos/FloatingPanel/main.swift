import Cocoa
import Carbon.HIToolbox
import WebKit

#if TEST
let home = URL(string: CommandLine.arguments[1])!
#else
let home = URL(string: "http://127.0.0.1:8765/")!
#endif
let width: CGFloat = 390

final class HUD: NSPanel {
    var editing = false
    var composing = false

    // Only a click or an explicit transfer from the selected island panel
    // gives this window navigation focus. A heartbeat never takes it.
    var navigationEnabled: () -> Bool = { false }
    var onNavigate: (String) -> Void = { _ in }
    private var selected = false
    func focusIsland() {
        guard isVisible, navigationEnabled() else { return }
        makeKey()
        selected = isKeyWindow
    }
    override func resignKey() {
        selected = false
        super.resignKey()
    }
    override func sendEvent(_ event: NSEvent) {
        if event.type == .leftMouseDown { focusIsland() }
        if handleIslandKey(event) { return }
        super.sendEvent(event)
    }
    func handleIslandKey(_ event: NSEvent) -> Bool {
        guard event.type == .keyDown, selected, isKeyWindow, isVisible, navigationEnabled(), !composing else { return false }
        let action: String
        let flags = event.modifierFlags.intersection([.command,.option,.control,.shift,.function])
        switch Int(event.keyCode) {
        case kVK_Escape where flags.isEmpty: action = "fold"
        case kVK_Tab where !editing && (flags.isEmpty || flags == .shift):
            action = flags.isEmpty ? "next" : "previous"
        default: return false
        }
        if !event.isARepeat { onNavigate(action) }
        return true
    }
    var onHide: (() -> Void)?
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
    override func performKeyEquivalent(with event: NSEvent) -> Bool {
        if isKeyWindow, event.modifierFlags.intersection(.deviceIndependentFlagsMask) == .command {
            switch event.charactersIgnoringModifiers {
            case "w": onHide?(); return true
            case "q": NSApp.terminate(nil); return true
            case "c": return NSApp.sendAction(#selector(NSText.copy(_:)), to: nil, from: self)
            case "v": return NSApp.sendAction(#selector(NSText.paste(_:)), to: nil, from: self)
            case "x": return NSApp.sendAction(#selector(NSText.cut(_:)), to: nil, from: self)
            case "a": return NSApp.sendAction(#selector(NSText.selectAll(_:)), to: nil, from: self)
            default: break
            }
        }
        return super.performKeyEquivalent(with: event)
    }
}

// Let WebKit receive the initial
// mouse event as-is, without activating the app or replaying a click.
final class MailWebView: WKWebView {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

final class Grip: NSView {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func resetCursorRects() { addCursorRect(bounds, cursor: .openHand) }
    override func mouseDown(with event: NSEvent) {
        NSCursor.closedHand.push()
        window?.performDrag(with: event)
        NSCursor.pop()
    }
}

final class PanelApp: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    let panel = HUD(contentRect: NSRect(x: 0, y: 0, width: width, height: 90),
                    styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
    let island = Island()
    let glass = NSGlassEffectView()
    lazy var item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    let menu = NSMenu()
    let grip = Grip()
    let offline = NSTextField(wrappingLabelWithString: "正在连接 Agent Mail…")
    var requested: CGFloat = 90
    var web: WKWebView!
    var retry: Timer?
    var moving = false
    var booted = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        for (name, action) in [("显示 / 隐藏", #selector(toggle)), ("折叠 / 展开", #selector(fold)),
                               ("移回屏幕边缘", #selector(reset)), ("重新载入", #selector(reloadIfSafe)),
                               ("在浏览器中打开", #selector(browser)), ("退出 Agent Mail Float", #selector(quit))] {
            menu.addItem(withTitle: name, action: action, keyEquivalent: "").target = self
        }
        #if !TEST
        item.button?.target = self
        item.button?.action = #selector(statusClick)
        item.button?.sendAction(on: [.leftMouseUp, .rightMouseUp])
        #endif
        badge(0)
        panel.navigationEnabled = { [weak self] in
            guard let self else { return false }
            return island.focusNavigation && island.anchor != nil && island.presented && !island.folded
        }
        panel.onNavigate = { [weak self] direction in
            if direction == "fold" { self?.present(false) }
            else { self?.navigate(direction) }
        }
        panel.onHide = { [weak self] in self?.present(false) }
        panel.title = "Agent Mail · human"
        panel.isFloatingPanel = true
        panel.level = .floating
        panel.hidesOnDeactivate = false
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.delegate = self
        panel.acceptsMouseMovedEvents = true
        glass.frame = panel.contentView!.bounds
        glass.wantsLayer = true
        glass.layer?.cornerCurve = .continuous
        glass.style = .regular
        glass.cornerRadius = 26
        #if compiler(>=6.4)
        if #available(macOS 27.0, *) { glass.effectIsInteractive = true }
        #endif
        let root = NSView(frame:glass.bounds)
        root.wantsLayer = true
        root.autoresizingMask = [.width,.height]
        glass.contentView = root
        panel.contentView = glass
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        let controller = config.userContentController
        controller.add(self, name: "agentMailFloat")
        for (resource, when) in [("identity", WKUserScriptInjectionTime.atDocumentStart), ("panel", .atDocumentEnd)] {
            var js = try! String(contentsOf: Bundle.main.url(forResource: resource, withExtension: "js")!, encoding: .utf8)
            #if TEST
            if resource == "identity" {
                js = "window.amFixture = true;\n" + js
            }
            #endif
            if resource == "panel" {
                let css = try! String(contentsOf: Bundle.main.url(forResource:"panel",withExtension:"css")!, encoding:.utf8)
                let serialized = try! JSONEncoder().encode(css)
                js = "window.__amCSS=" + String(decoding:serialized, as:UTF8.self) + ";\n" + js
            }
            controller.addUserScript(WKUserScript(source: js, injectionTime: when, forMainFrameOnly: true))
        }
        web = MailWebView(frame: root.bounds, configuration: config)
        web.underPageBackgroundColor = .clear
        web.setValue(false, forKey:"drawsBackground")
        web.autoresizingMask = [.width, .height]
        web.navigationDelegate = self
        web.isHidden = true
        root.addSubview(web)
        offline.frame = root.bounds.insetBy(dx: 14, dy: 20)
        offline.autoresizingMask = [.width, .height]
        offline.alignment = .center
        offline.font = NSFont.systemFont(ofSize: 13, weight: .medium)
        root.addSubview(offline)
        grip.frame = NSRect(x: 0, y: root.bounds.height - 52, width: 102, height: 52)
        grip.autoresizingMask = [.minYMargin]
        grip.toolTip = "按住移动 Agent Mail"
        root.addSubview(grip)
        restore()
        connectIsland()
        #if TEST
        runChecks()
        #endif
        load()
    }

    func checkDraft(_ proceed: @escaping (Bool) -> Void) {
        guard booted else { proceed(true); return }
        web.evaluateJavaScript("window.amHasDraft?.()") { result, _ in
            if (result as? Bool) == false { proceed(true); return }
            let alert = NSAlert()
            alert.messageText = "可能有未发送的草稿"
            alert.informativeText = "继续将清空当前写信和回复内容。隐藏窗口可以保留草稿。"
            alert.addButton(withTitle:"取消")
            alert.addButton(withTitle:"丢弃并继续")
            proceed(alert.runModal() == .alertSecondButtonReturn)
        }
    }
    @objc func reloadIfSafe() { checkDraft { if $0 { self.load() } } }
    func applicationShouldTerminate(_ sender:NSApplication) -> NSApplication.TerminateReply {
        guard booted else { return .terminateNow }
        checkDraft { sender.reply(toApplicationShouldTerminate:$0) }
        return .terminateLater
    }

    func load() {
        retry?.invalidate()
        booted = false
        web.load(URLRequest(url: home, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 6))
    }

    func disconnected() {
        booted = false
        recordCount(nil)
        offline.stringValue = "Agent Mail  ·  human\n本机服务未连接，正在重试…"
        offline.isHidden = false
        web.isHidden = true
        resize(90)
        retry?.invalidate()
        retry = Timer.scheduledTimer(withTimeInterval: 6, repeats: false) { [weak self] _ in
            Task { @MainActor in self?.load() }
        }
    }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        if (error as NSError).code != NSURLErrorCancelled { disconnected() }
    }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { disconnected() }
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { disconnected() }
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        webView.evaluateJavaScript("!!document.getElementById('am-bar')") { [weak self] result,_ in
            if (result as? Bool) != true { self?.disconnected() }
        }
    }
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        decisionHandler(action.request.url == home && action.targetFrame?.isMainFrame == true ? .allow : .cancel)
    }
    func userContentController(_ controller: WKUserContentController, didReceive msg: WKScriptMessage) {
        guard msg.frameInfo.isMainFrame, msg.frameInfo.request.url == home,
              let m = msg.body as? [String:Any] else { return }
        #if !TEST
        if m["role"] as? String == "human" {
            UserDefaults.standard.set(Date().timeIntervalSince1970, forKey:"humanReady")
        }
        #endif
        if let editing = m["editing"] as? Bool { panel.editing = editing }
        if let composing = m["composing"] as? Bool { panel.composing = composing }
        if let height = m["height"] as? CGFloat, height.isFinite {
            retry?.invalidate()
            let first = !booted
            booted = true
            offline.isHidden = true
            web.isHidden = false
            if first && island.folded { setFolded(true) }
            if island.folded == (height == 52) { resize(min(712, max(52, ceil(height)))) }
        }
        if let success = m["overview"] as? Bool {
            recordCount(success ? m["unread"] as? Int : nil)
        }
        switch m["action"] as? String {
        case "hide": present(false)
        case "fold": fold()
        case "expand": setFolded(false); present(true)
        default: break
        }
    }
    func badge(_ n:Int) {
        #if !TEST
        item.button?.image = NSImage(systemSymbolName: n > 0 ? "envelope.badge" : "envelope", accessibilityDescription: "Agent Mail")
        item.button?.toolTip = "Agent Mail · human · 未读 \(n)\n单击显隐，右键菜单"
        #endif
    }

    func restore() {
        #if !TEST
        if let pos = UserDefaults.standard.string(forKey: "topLeft") {
            let point = NSPointFromString(pos)
            if let screen = NSScreen.screens.first(where: { $0.frame.contains(point) }) {
                place(point, on: screen)
                return
            }
        }
        #endif
        positionDefault()
    }
    func positionDefault() {
        guard let screen = NSScreen.screens.first else { return }
        let bounds = screen.visibleFrame
        let clawd = !NSRunningApplication.runningApplications(withBundleIdentifier: "local.clawdstudio.float").isEmpty
        let x = clawd ? bounds.minX + 18 : bounds.maxX - width - 18
        place(NSPoint(x:x, y:bounds.maxY - 64), on:screen)
    }
    func place(_ point:NSPoint, on screen:NSScreen) {
        let bounds = screen.visibleFrame.insetBy(dx: 5, dy: 5)
        let h = min(requested, bounds.height)
        let x = max(bounds.minX, min(point.x, bounds.maxX - width))
        let y = max(bounds.minY, min(point.y, bounds.maxY) - h)
        let frame = NSRect(x:x, y:y, width:width, height:h)
        apply(frame)
    }
    func apply(_ frame: NSRect) {
        // Match the shared island. Preserve the native rim when expanded,
        // clipping the outside stroke only on the standalone compact bar.
        let compact = frame.height == 52
        let raised = !compact
        if panel.hasShadow != raised { panel.hasShadow = raised }
        let radius: CGFloat = compact ? 25 : 26
        if glass.cornerRadius != radius {
            glass.cornerRadius = radius
            glass.layer?.cornerRadius = compact ? radius : 0
            glass.layer?.masksToBounds = compact
        }
        if panel.frame != frame {
            moving = true
            panel.setFrame(frame, display:true)
            panel.invalidateShadow()
            moving = false
        }
    }
    func resize(_ height:CGFloat) {
        requested = height
        if let anchor = island.anchor, let screen = Island.screen(anchor) {
            apply(Island.layout(anchor, in:screen.visibleFrame.insetBy(dx:5,dy:5),
                                height:height, replacesIsland:island.replacesIsland))
        } else if let screen = panel.screen ?? NSScreen.main {
            place(NSPoint(x:panel.frame.minX, y:panel.frame.maxY), on:screen)
        }
    }
    func windowDidMove(_ note:Notification) {
        #if !TEST
        if !moving && island.anchor == nil {
            UserDefaults.standard.set(NSStringFromPoint(NSPoint(x:panel.frame.minX, y:panel.frame.maxY)), forKey:"topLeft")
        }
        #endif
    }
    func applicationDidChangeScreenParameters(_ notification:Notification) {
        if let rect = island.anchor {
            if Island.screen(rect) == nil { detach() } else { resize(requested) }
        } else { restore() }
    }
    func applicationShouldHandleReopen(_ sender:NSApplication, hasVisibleWindows flag:Bool) -> Bool {
        present(true)
        return true
    }
    @objc func statusClick() {
        if let button = item.button, NSApp.currentEvent?.type == .rightMouseUp || NSApp.currentEvent?.modifierFlags.contains(.control) == true {
            menu.popUp(positioning:nil, at:NSPoint(x:0, y:button.bounds.height), in:button)
        } else { toggle() }
    }
    @objc func fold() {
        if island.anchor != nil { toggle(); return }
        setFolded(!island.folded)
        present(true)
    }
    @objc func reset() {
        if island.anchor == nil {
            UserDefaults.standard.removeObject(forKey:"topLeft")
            positionDefault()
        }
        present(true)
    }
    @objc func toggle() { present(!island.presented) }
    @objc func browser() { NSWorkspace.shared.open(home) }
    @objc func quit() { NSApp.terminate(nil) }
}
let app = NSApplication.shared
let delegate = PanelApp()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
