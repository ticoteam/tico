import Observation
import os
import SafariServices
import SwiftUI
import TicoCore
import UIKit
import WebKit

/// One company's page: its WKWebView over its own website data store, the bridge when the server asks for it, and
/// the navigation rules (TicoCore Navigation). The web view can be unloaded and made again; the session stays.
@MainActor
final class CompanySession: NSObject, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    let companyId: String
    let origin: String
    let capabilities: ServerCapabilities
    private(set) var webView: WKWebView?
    /// The current document's generation: every bridge message and event must carry it.
    private(set) var docGen = 0
    private(set) var bridgeReady = false
    /// The server withdrew the bridge this page was made with (or changed its version): nothing more goes either way
    /// until the page is made again.
    private(set) var bridgeRevoked = false
    var filesOrigin: String?
    /// A sign-in chain the page's own sign-in started is under way (a server without native sign-in).
    private var signingIn = false
    var shownAt: Double = 0
    /// The main frame could not load: the Unreachable card shows this instead of a white page.
    private(set) var failure: String?
    private var themeObservation: NSKeyValueObservation?
    private var bridge: Bridge?
    private var keyboard: KeyboardControls?
    private var crashes = CrashLoop()
    /// The load the app started for a sign-in (POST /auth/session), and what to do once it has loaded.
    private var signInLoad: (navigation: WKNavigation, finished: () -> Void)?
    /// Each download under way, and the folder of its own it lands in.
    private var downloads: [ObjectIdentifier: URL] = [:]
    private let log = Logger(subsystem: "team.tico.ios", category: "page")

    init(company: Company, capabilities: ServerCapabilities) {
        companyId = company.id
        origin = company.origin
        self.capabilities = capabilities
        super.init()
    }

    var isLoaded: Bool { webView != nil }

    /// Makes the web view, in this company's own data store, and loads `url` (else the company's last place).
    func load(_ company: Company, store: WKWebsiteDataStore, url: String?) -> WKWebView {
        if let webView {
            if let url { open(url) }
            return webView
        }
        let config = WKWebViewConfiguration()
        config.websiteDataStore = store
        config.allowsInlineMediaPlayback = true
        config.mediaTypesRequiringUserActionForPlayback = []
        config.limitsNavigationsToAppBoundDomains = false
        config.defaultWebpagePreferences.preferredContentMode = .mobile
        let controller = WKUserContentController()
        bridge = capabilities.bridge ? Bridge.install(on: controller, session: self, origin: origin) : nil
        config.userContentController = controller
        let view = WKWebView(frame: .zero, configuration: config)
        view.navigationDelegate = self
        view.uiDelegate = self
        view.allowsBackForwardNavigationGestures = false
        view.allowsLinkPreview = false
        view.isInspectable = AddressPolicy.current == .debug
        view.isOpaque = false
        let lastColor = ThemeColors.color(for: companyId)
        view.backgroundColor = lastColor
        view.underPageBackgroundColor = lastColor
        view.scrollView.backgroundColor = lastColor
        view.scrollView.contentInsetAdjustmentBehavior = .automatic
        keyboard = KeyboardControls(view)
        themeObservation = view.observe(\.themeColor, options: [.new]) { [weak self] view, _ in
            MainActor.assumeIsolated {
                guard let self else { return }
                self.themeChanged(view.themeColor)
            }
        }
        webView = view
        let start = url ?? company.lastUrl.flatMap { Address.isAppURL($0, origin: origin) ? $0 : nil } ?? Address.appURL(origin)
        open(start)
        return view
    }

    func open(_ url: String) {
        guard let webView, let target = URL(string: url) else { return }
        failure = nil
        AppModel.shared.pool.noteChange()
        webView.load(URLRequest(url: target))
    }

    func reload() {
        failure = nil
        AppModel.shared.pool.noteChange()
        if webView?.url == nil { open(Address.appURL(origin)) } else { webView?.reload() }
    }

    /// Unloads the page. Native calls go on; the page adopts the call again when it loads (`calls.current()`).
    func unload() {
        themeObservation = nil
        webView?.stopLoading()
        webView?.navigationDelegate = nil
        webView?.uiDelegate = nil
        webView?.configuration.userContentController.removeAllScriptMessageHandlers()
        webView?.removeFromSuperview()
        webView = nil
        keyboard = nil
        bridge = nil
        bridgeReady = false
        signInLoad = nil
        docGen += 1
        AppModel.shared.calls.pageDetached(companyId)
    }

    /// Stops the bridge now: the page's messages are refused (its handler is gone), no event reaches it, and a document
    /// that loads next gets no `window.tico`. The page itself stays until it is made again.
    func revokeBridge() {
        guard !bridgeRevoked else { return }
        bridgeRevoked = true
        bridgeReady = false
        docGen += 1
        if let controller = webView?.configuration.userContentController {
            controller.removeScriptMessageHandler(forName: Bridge.handlerName, contentWorld: .page)
            controller.removeAllUserScripts()
        }
        bridge = nil
        AppModel.shared.calls.pageDetached(companyId)
        AppModel.shared.pool.noteChange()
    }

    /// The bridge's hello: a new document starts, and everything addressed to an older one is stale.
    func newDocument() -> Int {
        docGen += 1
        bridgeReady = true
        AppModel.shared.pageAttached(self)
        return docGen
    }

    /// Sends an event to this document, typed, through the bridge's receiver.
    func push(_ channel: String, _ payload: Any) {
        guard bridgeReady, !bridgeRevoked, let webView, BridgeArgs.onOwnOrigin(webView.url?.absoluteString, origin: origin) else { return }
        let gen = docGen
        webView.callAsyncJavaScript("window.__ticoReceive && window.__ticoReceive(channel, payload, gen)",
                                    arguments: ["channel": channel, "payload": payload, "gen": gen],
                                    in: nil, in: .page) { _ in }
    }

    /// Wakes the page's live stream after returning from background or switching back to a warm company.
    func wake() {
        push("wake", true)
    }

    /// A sign-in the app started: load an address on its origin, as the page. `finished` runs once that load (its
    /// redirects included) has finished, never for a later one.
    func load(_ request: URLRequest, finished: @escaping () -> Void) {
        failure = nil
        guard let navigation = webView?.load(request) else { return }
        signInLoad = (navigation, finished)
    }

    private func themeChanged(_ color: UIColor?) {
        guard let color else { return }
        ThemeColors.remember(color, for: companyId)
        webView?.backgroundColor = color
        webView?.underPageBackgroundColor = color
        webView?.scrollView.backgroundColor = color
        AppModel.shared.themeChanged(companyId, color)
    }

    private var navContext: NavContext {
        NavContext(origin: origin, signingIn: signingIn, nativeSignIn: capabilities.nativeSignIn,
                   others: AppModel.shared.store.model.addresses.filter { $0.id != companyId }, filesOrigin: filesOrigin)
    }

    // MARK: WKNavigationDelegate

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void)
    {
        guard let raw = action.request.url?.absoluteString else { return decisionHandler(.cancel) }
        if action.shouldPerformDownload, action.targetFrame?.isMainFrame ?? false, Navigation.downloadAllowed(raw, origin: origin) {
            return decisionHandler(.download)
        }
        guard action.targetFrame?.isMainFrame ?? false else {
            // A frame inside the page (a user-made page on the files origin, the /visuals/ redirect to it).
            if action.targetFrame == nil { return decisionHandler(.cancel) }
            return decisionHandler(Navigation.subframeAllowed(raw) ? .allow : .cancel)
        }
        if let from = webView.url?.absoluteString, signingIn, Navigation.leftSignIn(from: from, to: raw, origin: origin) {
            signingIn = false
        }
        let decision = Navigation.decide(raw, navContext)
        switch decision {
        case .stay:
            decisionHandler(.allow)
        case .signIn:
            signingIn = true
            decisionHandler(.allow)
        default:
            decisionHandler(.cancel)
            AppModel.shared.apply(decision, from: self)
        }
    }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        // The new document's hello (not this callback, which may come after it) moves the generation on.
        if let url = webView.url?.absoluteString {
            if Navigation.signInOver(url, origin: origin) { signingIn = false }
            AppModel.shared.store.setLastUrl(companyId, url)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping @MainActor @Sendable (WKNavigationResponsePolicy) -> Void)
    {
        let disposition = (response.response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Disposition")
        let download = response.isForMainFrame && Navigation.isDownload(canShowMIMEType: response.canShowMIMEType, contentDisposition: disposition)
        decisionHandler(download ? .download : .allow)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        failure = nil
        AppModel.shared.pool.noteChange()
        if let load = signInLoad, load.navigation === navigation {
            signInLoad = nil
            load.finished()
        }
        keyboard?.pageLoaded()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        loadFailed(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        loadFailed(error)
    }

    private func loadFailed(_ error: Error) {
        let ns = error as NSError
        // A cancelled load (a decision above, a newer load) is not a failure.
        if ns.domain == NSURLErrorDomain && ns.code == NSURLErrorCancelled { return }
        if ns.domain == "WebKitErrorDomain" && ns.code == 102 { return }
        failure = ns.domain == NSURLErrorDomain
            ? "Could not reach \(Address.hostOf(origin)). Check your connection and try again."
            : "\(Address.hostOf(origin)) did not load."
        AppModel.shared.pool.noteChange()
    }

    /// iOS ended this page's web content process (memory, a crash). The call, owned by Swift, goes on; the page loads
    /// again (now if on screen, else when shown) and adopts it. A page that keeps ending says so instead of reloading
    /// forever.
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        bridgeReady = false
        docGen += 1
        AppModel.shared.calls.pageDetached(companyId)
        let again = crashes.crashed(at: Date().timeIntervalSince1970)
        log.error("web content ended (again: \(again, privacy: .public))")
        guard AppModel.shared.pool.activeId == companyId else { return unload() }
        if again {
            // Through reload(), so a page that ended before its first load finished opens its start again.
            reload()
        } else {
            failure = "\(Address.hostOf(origin)) stopped working on this iPhone."
            AppModel.shared.pool.noteChange()
        }
    }

    // MARK: WKDownloadDelegate

    /// Each download lands in a folder of its own under the app's temporary directory, so two files of the same name
    /// never meet and the folder goes whole once shared.
    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String,
                  completionHandler: @escaping @MainActor @Sendable (URL?) -> Void)
    {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent("downloads", isDirectory: true)
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        do {
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        } catch {
            return completionHandler(nil)
        }
        downloads[ObjectIdentifier(download)] = folder
        completionHandler(folder.appendingPathComponent(Navigation.downloadFileName(suggestedFilename)))
    }

    func downloadDidFinish(_ download: WKDownload) {
        guard let folder = downloads.removeValue(forKey: ObjectIdentifier(download)) else { return }
        let files = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? []
        guard let file = files.first, let top = UIApplication.shared.topViewController else { return Self.remove(folder) }
        let share = UIActivityViewController(activityItems: [file], applicationActivities: nil)
        share.completionWithItemsHandler = { _, _, _, _ in Self.remove(folder) }
        if let popover = share.popoverPresentationController {
            popover.sourceView = top.view
            popover.sourceRect = CGRect(x: top.view.bounds.midX, y: top.view.bounds.midY, width: 0, height: 0)
            popover.permittedArrowDirections = []
        }
        top.present(share, animated: true)
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        if let folder = downloads.removeValue(forKey: ObjectIdentifier(download)) { Self.remove(folder) }
        log.error("download failed: \((error as NSError).code, privacy: .public)")
    }

    private nonisolated static func remove(_ folder: URL) {
        try? FileManager.default.removeItem(at: folder)
    }

    // MARK: WKUIDelegate

    /// No second window: the company's own address loads in this view (a file it answers with downloads), and the
    /// rest goes where the navigation rules send it.
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView?
    {
        guard let raw = action.request.url?.absoluteString else { return nil }
        switch Navigation.decideNewWindow(raw, navContext) {
        case .stay where action.shouldPerformDownload:
            webView.startDownload(using: action.request) { [weak self] download in download.delegate = self }
        case .stay, .signIn:
            webView.load(action.request)
        case let decision:
            AppModel.shared.apply(decision, from: self)
        }
        return nil
    }

    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin, initiatedByFrame frame: WKFrameInfo,
                 type: WKMediaCaptureType, decisionHandler: @escaping @MainActor @Sendable (WKPermissionDecision) -> Void)
    {
        let requesting = WebURL("\(origin.protocol)://\(origin.host)\(origin.port == 0 ? "" : ":\(origin.port)")")?.origin
        let allowed = Navigation.mediaCaptureAllowed(requestingOrigin: requesting, isMainFrame: frame.isMainFrame,
                                                     companyOrigin: self.origin, nativeCalls: capabilities.bridge)
        decisionHandler(allowed ? .prompt : .deny)
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping @MainActor @Sendable () -> Void)
    {
        AppModel.shared.presentAlert(message: message, confirm: false) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping @MainActor @Sendable (Bool) -> Void)
    {
        AppModel.shared.presentAlert(message: message, confirm: true, completion: completionHandler)
    }
}

/// The warm pool: at most three loaded pages (the one on screen and the two shown most recently), the oldest unloaded
/// first (TicoCore MemoryPool). A memory warning unloads every page but the one on screen.
@MainActor
@Observable
final class WebViewPool {
    private(set) var activeId: String?
    private(set) var activeWebView: WKWebView?
    /// Bumped on any change the screen draws (a failure, a load), so SwiftUI looks again.
    private(set) var revision = 0
    @ObservationIgnored private(set) var sessions: [String: CompanySession] = [:]

    func session(_ id: String?) -> CompanySession? { id.flatMap { sessions[$0] } }

    var activeFailure: String? {
        _ = revision
        return session(activeId)?.failure
    }

    var activeHasBridge: Bool {
        _ = revision
        guard let session = session(activeId) else { return false }
        return session.capabilities.bridge && !session.bridgeRevoked
    }

    func noteChange() { revision &+= 1 }

    /// Shows a company, loading its page if it is not warm, then trims the pool.
    func show(_ company: Company, url: String?, store: WKWebsiteDataStore, capabilities: ServerCapabilities, callCompany: String?) {
        let session: CompanySession
        // A page whose bridge was revoked is never shown again, even when its server now offers that bridge back.
        if let existing = sessions[company.id], existing.capabilities == capabilities, !existing.bridgeRevoked {
            session = existing
        } else {
            sessions[company.id]?.unload()
            session = CompanySession(company: company, capabilities: capabilities)
            sessions[company.id] = session
        }
        session.shownAt = Date().timeIntervalSince1970
        let view = session.load(company, store: store, url: url)
        activeId = company.id
        activeWebView = view
        trim(callCompany: callCompany)
        noteChange()
    }

    func trim(callCompany: String?) {
        let uses = sessions.values.map { MemoryPool.ViewUse(id: $0.companyId, loaded: $0.isLoaded, shownAt: $0.shownAt, inCall: $0.companyId == callCompany) }
        for id in MemoryPool.viewsToUnload(uses, activeId: activeId) { sessions[id]?.unload() }
    }

    func memoryWarning() {
        let uses = sessions.values.map { MemoryPool.ViewUse(id: $0.companyId, loaded: $0.isLoaded, shownAt: $0.shownAt) }
        for id in MemoryPool.viewsToUnloadUnderPressure(uses, activeId: activeId) { sessions[id]?.unload() }
    }

    /// Closes a company's page for good (it is being removed).
    func tearDown(_ id: String) {
        sessions[id]?.unload()
        sessions[id] = nil
        if activeId == id {
            activeId = nil
            activeWebView = nil
        }
        noteChange()
    }

    func pushAll(_ channel: String, payload: (CompanySession) -> Any) {
        for session in sessions.values where session.bridgeReady && !session.bridgeRevoked { session.push(channel, payload(session)) }
    }
}

/// The last theme color each company's page drew, so its next launch starts in that color instead of white.
enum ThemeColors {
    static func color(for companyId: String) -> UIColor {
        guard let hex = UserDefaults.standard.string(forKey: "tico.theme.\(companyId)"), let value = UInt32(hex, radix: 16) else {
            return .systemBackground
        }
        return UIColor(red: CGFloat((value >> 16) & 0xFF) / 255, green: CGFloat((value >> 8) & 0xFF) / 255,
                       blue: CGFloat(value & 0xFF) / 255, alpha: 1)
    }

    static func remember(_ color: UIColor, for companyId: String) {
        var r: CGFloat = 0, g: CGFloat = 0, b: CGFloat = 0, a: CGFloat = 0
        guard color.getRed(&r, green: &g, blue: &b, alpha: &a) else { return }
        let value = (Int(r * 255) << 16) | (Int(g * 255) << 8) | Int(b * 255)
        UserDefaults.standard.set(String(value, radix: 16), forKey: "tico.theme.\(companyId)")
    }
}

/// Hosts the active company's web view. Swapping companies swaps the subview; the others stay warm off screen.
struct CompanyWebContainer: UIViewRepresentable {
    let webView: WKWebView?

    func makeUIView(context: Context) -> HostView { HostView() }

    func updateUIView(_ host: HostView, context: Context) { host.show(webView) }

    final class HostView: UIView {
        private weak var current: WKWebView?

        func show(_ webView: WKWebView?) {
            guard current !== webView else { return }
            current?.removeFromSuperview()
            current = webView
            guard let webView else { return }
            webView.translatesAutoresizingMaskIntoConstraints = false
            addSubview(webView)
            NSLayoutConstraint.activate([
                webView.leadingAnchor.constraint(equalTo: leadingAnchor),
                webView.trailingAnchor.constraint(equalTo: trailingAnchor),
                webView.topAnchor.constraint(equalTo: topAnchor),
                webView.bottomAnchor.constraint(equalTo: bottomAnchor),
            ])
        }
    }
}

/// Takes the grey previous, next and Done bar off the keyboard for this web view's fields, and closes the keyboard on a
/// drag down the page instead, keeping the field's draft unsaved (TicoCore KeyboardBar). WebKit has no setting for the
/// bar: it is the `inputAccessoryView` of WebKit's content view, the fields' first responder, so that view's class is
/// swapped for a subclass whose bar is nil. Only a page that can close the keyboard itself loses the bar: each loaded
/// page is asked, and a page from an older server keeps its Done.
@MainActor
final class KeyboardControls: NSObject, UIGestureRecognizerDelegate {
    private weak var webView: WKWebView?
    private var closedThisDrag = false

    init(_ webView: WKWebView) {
        self.webView = webView
        super.init()
        let drag = UIPanGestureRecognizer(target: self, action: #selector(dragged(_:)))
        drag.cancelsTouchesInView = false
        drag.delaysTouchesBegan = false
        drag.delaysTouchesEnded = false
        drag.delegate = self
        webView.addGestureRecognizer(drag)
    }

    /// A page finished loading: the bar comes off when it can close the keyboard itself, and is back when it cannot.
    func pageLoaded() {
        webView?.evaluateJavaScript(KeyboardBar.probeScript) { [weak self] answer, _ in
            let closes = KeyboardBar.pageCloses(answer)
            MainActor.assumeIsolated {
                guard let self, let webView = self.webView else { return }
                Self.showBar(!closes, in: webView)
            }
        }
    }

    @objc private func dragged(_ drag: UIPanGestureRecognizer) {
        switch drag.state {
        case .began:
            closedThisDrag = false
        case .changed:
            guard !closedThisDrag, let webView, Self.contentView(of: webView)?.isFirstResponder == true else { return }
            let moved = drag.translation(in: webView)
            guard KeyboardBar.closes(dx: Double(moved.x), dy: Double(moved.y)) else { return }
            closedThisDrag = true
            webView.evaluateJavaScript(KeyboardBar.closeScript, completionHandler: nil)
        default:
            break
        }
    }

    /// The page keeps scrolling under the drag.
    func gestureRecognizer(_ gestureRecognizer: UIGestureRecognizer,
                           shouldRecognizeSimultaneouslyWith otherGestureRecognizer: UIGestureRecognizer) -> Bool
    {
        true
    }

    private static func contentView(of webView: WKWebView) -> UIView? {
        webView.scrollView.subviews.first { KeyboardBar.isContentView(NSStringFromClass(type(of: $0))) }
    }

    /// Swaps the content view between WebKit's own class (the bar) and its barless subclass, made once per class.
    private static func showBar(_ show: Bool, in webView: WKWebView) {
        guard let content = contentView(of: webView) else { return }
        let now: AnyClass = type(of: content)
        let name = NSStringFromClass(now)
        if show {
            // the barless subclass's superclass is WebKit's own
            if KeyboardBar.barless(name) == nil, let base = class_getSuperclass(now) { object_setClass(content, base) }
            return
        }
        guard let barless = KeyboardBar.barless(name) else { return }
        if let made: AnyClass = NSClassFromString(barless) {
            object_setClass(content, made)
            return
        }
        let getter = #selector(getter: UIResponder.inputAccessoryView)
        guard let method = class_getInstanceMethod(UIResponder.self, getter),
              let made = objc_allocateClassPair(now, barless, 0) else { return }
        let noBar: @convention(block) (AnyObject) -> UIView? = { _ in nil }
        class_addMethod(made, getter, imp_implementationWithBlock(unsafeBitCast(noBar, to: AnyObject.self)),
                        method_getTypeEncoding(method))
        objc_registerClassPair(made)
        object_setClass(content, made)
    }
}

/// Opens an https page in an in-app Safari view (its own cookies, never a company's), and a mail link in the system.
enum ExternalLinks {
    @MainActor
    static func open(_ raw: String) {
        guard let url = URL(string: raw), let scheme = url.scheme?.lowercased() else { return }
        if scheme == "https" {
            guard let top = UIApplication.shared.topViewController else { return }
            let safari = SFSafariViewController(url: url)
            safari.dismissButtonStyle = .close
            top.present(safari, animated: true)
        } else if scheme == "mailto" {
            UIApplication.shared.open(url)
        }
    }
}

extension UIApplication {
    var keyWindow: UIWindow? {
        connectedScenes.compactMap { $0 as? UIWindowScene }.flatMap(\.windows).first { $0.isKeyWindow }
    }

    var topViewController: UIViewController? {
        var top = keyWindow?.rootViewController
        while let presented = top?.presentedViewController { top = presented }
        return top
    }
}
