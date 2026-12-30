import Cocoa
import WebKit

// Never follow a service redirect, including while the web view is suspended.
private final class LocalOnly: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

struct MailStatus: Equatable {
    var unread = 0
    var roomUnread = 0
    var online = false
    var expanded = false
    var reviews = 0
    var confirmations = 0
    var payload: [String:Any] {
        ["unread":unread, "room_unread":roomUnread, "expanded":expanded, "online":online,
         "reviews":reviews, "confirmations":confirmations]
    }
}

struct OwnerCounts: Decodable {
    let unread: Int
    var roomUnread: Int?
    var reviews: Int?
    var confirmations: Int?

    enum CodingKeys: String, CodingKey {
        case unread
        case roomUnread = "room_unread"
        case reviews
        case confirmations
    }
}

@MainActor final class Island {
    static let host = Notification.Name("local.clawdstudio.island.host.v1")
    static let command = Notification.Name("local.clawdstudio.island.command.v1")
    static let mail = Notification.Name("local.clawdstudio.island.mail.v1")
    var anchor: NSRect?
    var panelDrag = false
    var dragAnchor: NSRect?
    var replacesIsland = false
    var focusNavigation = false
    var lastSeen: Date?
    var standaloneVisible = true
    var startup = true
    var presented = false
    var folded = false
    // Glass Island sends a pulse every 2 s and drops a silent peer after 6 s.
    // Coalesce layout bursts without tying presence to the slower badge poll.
    static let hostReplySpacing: TimeInterval = 1
    static let keepaliveInterval: TimeInterval = 30
    static let activeRefreshInterval: TimeInterval = 15
    static let backgroundRefreshInterval: TimeInterval = 30
    static let fullRefreshInterval: TimeInterval = 120
    var status = MailStatus()
    var lastPost: MailStatus?
    var lastPublish = Date.distantPast
    var lastOverview = Date.distantPast
    var lastReviews = Date.distantPast
    var lastFullRefresh = Date.distantPast
    var lastRevision: String?
    var refreshing = false
    var pulse: Timer?
    var expiry: Timer?
    let session = URLSession(configuration: .ephemeral, delegate: LocalOnly(), delegateQueue: nil)
    #if TEST
    var simulatedPosts = [[String:Any]]()
    #endif

    static func bool(_ value: Any?) -> Bool? {
        guard let n = value as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID() else { return nil }
        return n.boolValue
    }

    static func screen(_ rect: NSRect) -> NSScreen? {
        func area(_ screen: NSScreen) -> CGFloat {
            let part = screen.frame.intersection(rect)
            return part.isNull ? 0 : part.width * part.height
        }
        return NSScreen.screens.filter { area($0) > 0 }.max { area($0) < area($1) }
    }

    static func frame(_ value: Any?) -> NSRect? {
        guard let text = value as? String, text.count < 200, text.hasPrefix("{{"), text.hasSuffix("}}") else { return nil }
        let rect = NSRectFromString(text)
        guard [rect.minX,rect.minY,rect.width,rect.height].allSatisfy({ $0.isFinite && abs($0)<100000 }),
              rect.width > 0, rect.height > 0, screen(rect) != nil else { return nil }
        return rect
    }

    static func layout(_ anchor: NSRect, in bounds: NSRect, height: CGFloat,
                       panelWidth: CGFloat = compactWidth,
                       replacesIsland: Bool = false) -> NSRect {
        let w = min(panelWidth, bounds.width)
        let x = max(bounds.minX,min(anchor.midX - w/2,bounds.maxX-w))
        // A capable host vacates the compact frame, but keeps its logical
        // anchor alive. Legacy hosts still need space above the mail panel.
        if replacesIsland {
            let h = min(height, bounds.height)
            let y = max(bounds.minY, min(anchor.maxY, bounds.maxY) - h)
            return NSRect(x:x, y:y, width:w, height:h)
        }
        let top = min(bounds.maxY,anchor.minY-6)
        let below = top-bounds.minY
        let above = bounds.maxY-anchor.maxY-6
        if below >= height {
            return NSRect(x:x,y:top-height,width:w,height:height)
        }
        if anchor.maxX+6+w <= bounds.maxX || anchor.minX-6-w >= bounds.minX {
            let side = anchor.maxX+6+w <= bounds.maxX ? anchor.maxX+6 : anchor.minX-6-w
            let h = min(height,bounds.height)
            return NSRect(x:side,y:max(bounds.minY,min(bounds.maxY,anchor.maxY)-h),width:w,height:h)
        }
        let h = min(height,max(min(90,bounds.height),below,above))
        let y = above > below ? anchor.maxY+6 : top-h
        return NSRect(x:x,y:max(bounds.minY,min(y,bounds.maxY-h)),width:w,height:h)
    }
}

extension PanelApp {
    func connectIsland() {
        #if !TEST
        let center = DistributedNotificationCenter.default()
        center.addObserver(self, selector:#selector(hostChanged(_:)), name:Island.host, object:nil, suspensionBehavior:.deliverImmediately)
        center.addObserver(self, selector:#selector(commandReceived(_:)), name:Island.command, object:nil, suspensionBehavior:.deliverImmediately)
        let pulse = Timer(timeInterval:5, repeats:true) { [weak self] _ in
            MainActor.assumeIsolated { self?.heartbeat() }
        }
        island.pulse = pulse
        RunLoop.main.add(pulse,forMode:.common)
        DispatchQueue.main.asyncAfter(deadline:.now()+2.25) { [weak self] in self?.finishStartup() }
        publish()
        #endif
    }

    func applicationWillTerminate(_ notification: Notification) {
        // Release the compact slot immediately on a normal quit.
        if island.replacesIsland && island.presented { present(false) }
        #if !TEST
        DistributedNotificationCenter.default().removeObserver(self)
        #endif
        island.pulse?.invalidate()
        island.expiry?.invalidate()
        island.session.invalidateAndCancel()
    }

    func finishStartup() {
        guard island.startup else { return }
        island.startup = false
        if island.anchor == nil && island.standaloneVisible { present(true) }
    }

    @objc func hostChanged(_ note: Notification) {
        guard let info = note.userInfo, let visible = Island.bool(info["visible"]) else { return }
        if !visible { detach(); return }
        guard let expanded = Island.bool(info["expanded"]), let rect = Island.frame(info["frame"]) else { return }
        island.focusNavigation = Island.bool(info["focusNavigation"]) == true
        island.panelDrag = Island.bool(info["panelDrag"]) == true
        attach(rect, replacesIsland:Island.bool(info["mailReplacesIsland"]) == true)
        if expanded && island.presented { present(false) }
        if abs(island.lastPublish.timeIntervalSinceNow) >= Island.hostReplySpacing {
            publish(force: true)
        }
    }

    @objc func commandReceived(_ note: Notification) {
        guard let info = note.userInfo, info["target"] as? String == "mail",
              let action = info["action"] as? String, action == "show" || action == "hide",
              let rect = Island.frame(info["frame"]) else { return }
        attach(rect, replacesIsland:Island.bool(info["mailReplacesIsland"]) == true)
        present(action == "show")
        if action == "show", Island.bool(info["focus"]) == true { panel.focusIsland() }
        if action == "show", Island.bool(info["review"]) == true {
            // The host may request this read-only view, never a specific mail action.
            web.evaluateJavaScript("window.dispatchEvent(new Event('am-open-reviews'))")
        }
    }

    // Preview locally so a heartbeat cannot move the window under the cursor.
    // Only the final geometry crosses the process boundary.
    func moveShared(_ point:NSPoint, offset:NSPoint, finished:Bool) {
        guard island.panelDrag, island.replacesIsland, island.presented, !island.folded,
              var anchor = island.anchor,
              let screen = NSScreen.screens.first(where:{ $0.frame.contains(point) }) ?? panel.screen else { return }
        let b = screen.visibleFrame.insetBy(dx:6,dy:6)
        let center = min(b.maxX-anchor.width/2,max(b.minX+anchor.width/2,point.x-offset.x))
        let top = min(b.maxY,max(b.minY+anchor.height,point.y-offset.y))
        anchor.origin = NSPoint(x:center-anchor.width/2,y:top-anchor.height)
        island.dragAnchor = anchor
        resize(requested)
        guard finished else { return }
        island.dragAnchor = nil
        island.anchor = anchor
        let info = ["source":"mail","frame":NSStringFromRect(panel.frame)]
        #if TEST
        island.simulatedPosts.append(info)
        #else
        DistributedNotificationCenter.default().postNotificationName(
            Notification.Name("local.clawdstudio.island.move.v1"),object:nil,userInfo:info,deliverImmediately:true)
        #endif
    }

    func navigate(_ direction: String) {
        guard island.focusNavigation, island.anchor != nil, island.presented, !island.folded,
              direction == "next" || direction == "previous" else { return }
        let info = ["source":"mail","direction":direction]
        #if TEST
        island.simulatedPosts.append(info)
        #else
        DistributedNotificationCenter.default().postNotificationName(
            Notification.Name("local.clawdstudio.island.navigate.v1"),object:nil,userInfo:info,deliverImmediately:true)
        #endif
    }

    func attach(_ rect: NSRect, replacesIsland: Bool) {
        let first = island.anchor == nil
        let changed = rect != island.anchor || replacesIsland != island.replacesIsland
        island.replacesIsland = replacesIsland
        island.anchor = rect
        island.lastSeen = Date()
        island.startup = false
        #if !TEST
        island.expiry?.invalidate()
        let timer = Timer(timeInterval:6.01,repeats:false) { [weak self] _ in
            MainActor.assumeIsolated { self?.expire(at:Date()) }
        }
        island.expiry = timer
        RunLoop.main.add(timer,forMode:.common)
        #endif
        grip.isHidden = !island.panelDrag || !replacesIsland
        if grip.isHidden { island.dragAnchor = nil }
        if first {
            let publishedBefore = island.lastPublish
            if island.folded { present(false) }
            if island.lastPublish == publishedBefore { publish(force: true) }
        }
        if changed { resize(requested) }
    }

    func expire(at date: Date) {
        if let seen = island.lastSeen, date.timeIntervalSince(seen) > 6 { detach() }
    }

    func detach() {
        guard island.anchor != nil else { return }
        island.expiry?.invalidate()
        island.focusNavigation = false
        island.panelDrag = false
        island.dragAnchor = nil
        island.anchor = nil
        island.replacesIsland = false
        island.lastSeen = nil
        grip.isHidden = false
        restore()
        if !island.presented && island.standaloneVisible {
            setFolded(true)
            present(true)
        }
    }

    func setFolded(_ fold: Bool) {
        island.folded = fold
        if fold { resize(52) }
        if booted {
            web.evaluateJavaScript("window.amSetFolded?.(\(fold))")
        }
        #if !TEST
        if !fold && island.presented { refreshIfStale() }
        #endif
    }

    func present(_ visible: Bool) {
        island.startup = false
        if island.anchor == nil { island.standaloneVisible = visible }
        if visible && island.anchor != nil && island.folded { setFolded(false) }
        if !visible { island.dragAnchor = nil }
        island.presented = visible
        #if !TEST
        if visible {
            if !panel.isVisible { panel.orderFrontRegardless() }
            refreshIfStale()
        } else { panel.orderOut(nil) }
        #endif
        publish()
    }

    func publish(force: Bool = false, at now: Date = Date()) {
        island.status.expanded = island.presented && !island.folded
        let status = island.status
        guard force || status != island.lastPost else { return }
        island.lastPost = status
        island.lastPublish = now
        #if TEST
        island.simulatedPosts.append(status.payload)
        #else
        DistributedNotificationCenter.default().postNotificationName(Island.mail, object:nil,
            userInfo:status.payload, deliverImmediately:true)
        #endif
    }

    func refreshIfStale() {
        guard !island.refreshing,
              Date().timeIntervalSince(min(island.lastOverview, island.lastReviews)) >= 5 else { return }
        island.refreshing = true
        Task { await refreshCount(force: true); island.refreshing = false }
    }

    func heartbeat(at now: Date = Date()) {
        expire(at: now)
        let keepalive = now.timeIntervalSince(island.lastPublish) >= Island.keepaliveInterval
        publish(force: keepalive, at: now)
        // The web app skips overview refreshes when hidden or editing.
        let interval = (island.presented && !island.folded) ? Island.activeRefreshInterval : Island.backgroundRefreshInterval
        if now.timeIntervalSince(min(island.lastOverview, island.lastReviews)) >= interval && !island.refreshing {
            island.refreshing = true
            Task { await refreshCount(); island.refreshing = false }
        }
    }

    func recordCount(_ count: Int?) {
        island.lastOverview = Date()
        island.status.online = count != nil
        if let n = count, n >= 0 {
            island.status.unread = n
            badge(n)
        }
        publish()
    }

    func recordRoomUnread(_ count: Int?) {
        guard let n = count, n >= 0 else { return }
        island.status.roomUnread = n
        publish()
    }

    func recordReviews(_ total: Int, _ ready: Int) {
        guard total >= 0, ready >= 0, ready <= total else { return }
        island.lastReviews = Date()
        island.status.reviews = total
        island.status.confirmations = ready
        publish()
    }

    static func ownerCounts(fetch: (String) async throws -> (Int, Data)) async throws -> OwnerCounts {
        struct Counts: Decodable { let unread: Int }
        struct Mailboxes: Decodable { let boxes: [Counts] }
        struct Overview: Decodable { let counts: Counts }
        let decoder = JSONDecoder()
        let (status, data) = try await fetch("api/mailboxes?unread=1&reviews=1")
        if status == 200, let total = try? decoder.decode(OwnerCounts.self, from:data) {
            guard total.unread >= 0 else { throw URLError(.cannotParseResponse) }
            return total
        }
        // Older services ignore the query and return each mailbox's owner count.
        // A failed request must not replace the last known total with a partial count.
        guard status == 200 || status == 404 else { throw URLError(.badServerResponse) }
        let boxes = status == 404 ? [] : try decoder.decode(Mailboxes.self, from:data).boxes
        let (code, body) = try await fetch("api/overview?agent=human")
        guard code == 200 else { throw URLError(.badServerResponse) }
        var total = try decoder.decode(Overview.self, from:body).counts.unread
        guard total >= 0 else { throw URLError(.cannotParseResponse) }
        for box in boxes {
            guard box.unread >= 0, box.unread <= Int.max - total else { throw URLError(.cannotParseResponse) }
            total += box.unread
        }
        return OwnerCounts(unread: total)
    }

    static func mailRevision(fetch: (String) async throws -> (Int, Data)) async -> String? {
        struct Revision: Decodable { let revision: String }
        guard let (status, data) = try? await fetch("api/mail-revision"),
              status == 200,
              let rev = try? JSONDecoder().decode(Revision.self, from: data),
              !rev.revision.isEmpty else { return nil }
        return rev.revision
    }

    func refreshCount(force: Bool = false) async {
        let previous = island.lastOverview
        let reviewsAt = island.lastReviews
        let fetch: (String) async throws -> (Int, Data) = { [self] path in
            let url = URL(string:path, relativeTo:home)!.absoluteURL
            let request = URLRequest(url:url, cachePolicy:.reloadIgnoringLocalCacheData, timeoutInterval:4)
            let (data, response) = try await island.session.data(for:request)
            return ((response as? HTTPURLResponse)?.statusCode ?? 0, data)
        }
        let now = Date()
        var rev: String? = nil
        if !force && island.status.online && now.timeIntervalSince(island.lastFullRefresh) < Island.fullRefreshInterval {
            rev = await Self.mailRevision(fetch: fetch)
            if let rev, rev == island.lastRevision {
                if previous == island.lastOverview { island.lastOverview = now }
                if reviewsAt == island.lastReviews { island.lastReviews = now }
                return
            }
        }
        let count = try? await Self.ownerCounts(fetch: fetch)
        if count != nil {
            island.lastFullRefresh = Date()
            if rev == nil { rev = await Self.mailRevision(fetch: fetch) }
            if let rev { island.lastRevision = rev }
        } else {
            island.lastRevision = nil
        }
        if reviewsAt == island.lastReviews {
            island.lastReviews = Date()
            if let total = count?.reviews, let ready = count?.confirmations {
                recordReviews(total, ready)
            }
        }
        if previous == island.lastOverview {
            if let ru = count?.roomUnread, ru >= 0 {
                island.status.roomUnread = ru
            }
            recordCount(count?.unread)
        }
    }
}
