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
    /// WebContent process terminated while backgrounded: reload cleanly on foreground without burning CrashLoop.
    private(set) var needsReloadOnForeground = false
    private var liveMicrophone = false
    private var captureObservation: NSKeyValueObservation?
    private var themeObservation: NSKeyValueObservation?
    private var bridge: Bridge?
    private var keyboard: KeyboardControls?
    private var crashes = CrashLoop()
    /// The load the app started for a sign-in (POST /auth/session), and what to do once it finishes or fails.
    private var signInLoad: (navigation: WKNavigation, finished: () -> Void, failed: () -> Void)?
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

    var isShowingAppPage: Bool {
        guard let raw = webView?.url?.absoluteString else { return false }
        return Address.isAppURL(raw, origin: origin)
    }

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
        // A permission sheet can outlive a switch or hang-up. Stop even a late grant in the warm view.
        captureObservation = view.observe(\.microphoneCaptureState, options: [.new]) { [weak self] view, _ in
            MainActor.assumeIsolated {
                guard let self, view === self.webView, view.microphoneCaptureState != .none else { return }
                if !self.canCapture || (self.capabilities.bridge && !self.liveMicrophone) { self.stopCapture() }
            }
        }
        webView = view
        let start = url ?? company.lastUrl.flatMap { Address.isAppURL($0, origin: origin) ? $0 : nil } ?? Address.appURL(origin)
        open(start)
        return view
    }

    func open(_ url: String) {
        failSignInLoad()
        guard let webView, let target = URL(string: url) else { return }
        failure = nil
        needsReloadOnForeground = false
        AppModel.shared.pool.noteChange()
        webView.load(URLRequest(url: target))
    }

    func reload() {
        failSignInLoad()
        failure = nil
        needsReloadOnForeground = false
        AppModel.shared.pool.noteChange()
        if webView?.url == nil { open(Address.appURL(origin)) } else { webView?.reload() }
    }

    /// Shows a retry/switch prompt if native sign-in was cancelled before any page committed in this web view.
    func markSignInCancelled() {
        guard webView?.url == nil else { return }
        failure = "Sign-in was cancelled. Tap Try again to sign in."
        AppModel.shared.pool.noteChange()
    }

    /// Unloads the page. Native calls go on; the page adopts the call again when it loads (`calls.current()`).
    func unload() {
        stopCapture()
        captureObservation = nil
        failSignInLoad()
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
        needsReloadOnForeground = false
        if !downloads.isEmpty {
            let folders = Array(downloads.values)
            downloads.removeAll()
            Task.detached(priority: .utility) {
                for folder in folders { Self.remove(folder) }
            }
        }
        docGen += 1
        AppModel.shared.calls.pageDetached(companyId)
    }

    /// Removes orphaned temporary download folders left behind by an earlier crash or app termination.
    static func sweepTemporaryDownloads() {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("downloads", isDirectory: true)
        Task.detached(priority: .utility) {
            try? FileManager.default.removeItem(at: root)
        }
    }

    /// Stops the bridge now: the page's messages are refused (its handler is gone), no event reaches it, and a document
    /// that loads next gets no `window.tico`. The page itself stays until it is made again.
    func revokeBridge() {
        guard !bridgeRevoked else { return }
        stopCapture()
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
        stopCapture()
        docGen += 1
        bridgeReady = true
        AppModel.shared.pageAttached(self)
        AppModel.shared.pool.noteChange()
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

    /// Re-checks whether the loaded app page can close the keyboard itself (e.g. once React mounts and reports in).
    func recheckKeyboardBar() {
        keyboard?.recheckIfNeeded()
    }

    /// A sign-in the app started: load an address on its origin, as the page. `finished` runs once that load (its
    /// redirects included) has finished; `failed` runs if the load fails, terminates, or is redirected back to sign-in.
    func load(_ request: URLRequest, finished: @escaping () -> Void, failed: @escaping () -> Void) {
        failure = nil
        needsReloadOnForeground = false
        guard let navigation = webView?.load(request) else {
            failed()
            return
        }
        signInLoad = (navigation, finished, failed)
    }

    /// Clears a completed sign-in load without triggering its failure callback (e.g. when reportSelf confirmed early).
    func clearSignInLoad() {
        signInLoad = nil
    }

    private func failSignInLoad() {
        guard let load = signInLoad else { return }
        signInLoad = nil
        webView?.stopLoading()
        load.failed()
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
        if action.targetFrame == nil {
            decisionHandler(.cancel)
            handleNewWindow(webView, action: action)
            return
        }
        if action.shouldPerformDownload, action.targetFrame?.isMainFrame ?? false, Navigation.downloadAllowed(raw, origin: origin) {
            return decisionHandler(.download)
        }
        guard action.targetFrame?.isMainFrame ?? false else {
            // A frame inside the page (a user-made page on the files origin, the /visuals/ redirect to it).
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
            if signInLoad != nil {
                // POST /auth/session redirected back to sign-in or off-app: fail the finishing sign-in fast.
                failSignInLoad()
                return
            }
            AppModel.shared.apply(decision, from: self)
        }
    }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        // The new document's hello (not this callback, which may come after it) moves the generation on.
        if let url = webView.url?.absoluteString {
            if Navigation.signInOver(url, origin: origin) { signingIn = false }
            if !Address.isAppURL(url, origin: origin) {
                stopCapture()
                bridgeReady = false
                keyboard?.restoreBar()
                AppModel.shared.pool.noteChange()
            } else {
                keyboard?.onAppCommit()
            }
            AppModel.shared.store.setLastUrl(companyId, url)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping @MainActor @Sendable (WKNavigationResponsePolicy) -> Void)
    {
        let http = response.response as? HTTPURLResponse
        let status = http?.statusCode ?? 0
        if response.isForMainFrame, signInLoad != nil, status >= 400 || !response.canShowMIMEType {
            decisionHandler(.cancel)
            failSignInLoad()
            return
        }
        let disposition = http?.value(forHTTPHeaderField: "Content-Disposition")
        let download = response.isForMainFrame && Navigation.isDownload(canShowMIMEType: response.canShowMIMEType, contentDisposition: disposition)
        if response.isForMainFrame, !download, status >= 500 {
            decisionHandler(.cancel)
            bridgeReady = false
            failure = "\(Address.hostOf(origin)) is temporarily unavailable (HTTP \(status))."
            AppModel.shared.pool.noteChange()
            return
        }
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
        loadFailed(error, navigation: navigation)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        loadFailed(error, navigation: navigation)
    }

    private func loadFailed(_ error: Error, navigation: WKNavigation?) {
        if let load = signInLoad, load.navigation === navigation {
            signInLoad = nil
            load.failed()
            return
        }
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
    /// again (now if active in foreground, on next foreground if backgrounded, else when shown) and adopts it. A page
    /// that keeps ending in the foreground says so instead of reloading forever.
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        failSignInLoad()
        bridgeReady = false
        docGen += 1
        AppModel.shared.calls.pageDetached(companyId)
        AppModel.shared.pool.noteChange()
        guard AppModel.shared.pool.activeId == companyId else { return unload() }
        if UIApplication.shared.applicationState != .active {
            // Do not reload in the background (often stalls blank or burns CrashLoop); reload cleanly on foreground.
            needsReloadOnForeground = true
            log.notice("web content ended in background; deferring reload until foreground")
            return
        }
        let again = crashes.crashed(at: Date().timeIntervalSince1970)
        log.error("web content ended (again: \(again, privacy: .public))")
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
    /// rest goes where the navigation rules send it. Shared by decidePolicyFor (`targetFrame == nil` for `<a target="_blank">`)
    /// and createWebViewWith (JS `window.open`).
    private func handleNewWindow(_ webView: WKWebView, action: WKNavigationAction) {
        guard let raw = action.request.url?.absoluteString else { return }
        // Handle main-frame target="_blank" downloads first so blob:/data: downloads aren't blocked by HTTP-only rules.
        if action.shouldPerformDownload, action.sourceFrame.isMainFrame, Navigation.downloadAllowed(raw, origin: origin) {
            webView.startDownload(using: action.request) { [weak self] download in download.delegate = self }
            return
        }
        // A sandboxed iframe (e.g. user-authored filesOrigin page) must never trigger GET /api/v2/logout or /auth/* top-level.
        if !action.sourceFrame.isMainFrame, Address.originOf(raw) == origin, !Address.isPageURL(raw, origin: origin) {
            return
        }
        switch Navigation.decideNewWindow(raw, navContext) {
        case .stay, .signIn:
            webView.load(action.request)
        case let decision:
            AppModel.shared.apply(decision, from: self)
        }
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView?
    {
        handleNewWindow(webView, action: action)
        return nil
    }

    var activePage: Bool {
        guard let webView else { return false }
        return AppModel.shared.pool.activeWebView === webView && isShowingAppPage
            && (!capabilities.bridge || (bridgeReady && !bridgeRevoked))
    }

    private var canCapture: Bool { activePage && !AppModel.shared.calls.microphoneBusy }

    /// Only a page with the Live controls can opt in. WebKit still prompts for permission.
    func beginLiveMicrophone() -> Bool {
        guard canCapture else { return false }
        liveMicrophone = true
        return true
    }

    func stopCapture() {
        liveMicrophone = false
        if let webView, webView.microphoneCaptureState != .none {
            webView.setMicrophoneCaptureState(.none, completionHandler: nil)
        }
    }

    /// The native join holds a ticket so a new Live request cannot start while WebKit is stopping.
    func yieldMicrophone() async {
        liveMicrophone = false
        if let webView, webView.microphoneCaptureState != .none {
            await webView.setMicrophoneCaptureState(.none)
        }
    }

    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin, initiatedByFrame frame: WKFrameInfo,
                 type: WKMediaCaptureType, decisionHandler: @escaping @MainActor @Sendable (WKPermissionDecision) -> Void)
    {
        let requesting = WebURL("\(origin.protocol)://\(origin.host)\(origin.port == 0 ? "" : ":\(origin.port)")")?.origin
        let allowed = Navigation.mediaCaptureAllowed(requestingOrigin: requesting, isMainFrame: frame.isMainFrame,
                                                     companyOrigin: self.origin, nativeCalls: capabilities.bridge,
                                                     liveAudio: liveMicrophone && type == .microphone,
                                                     activePage: webView === self.webView && activePage,
                                                     callBusy: AppModel.shared.calls.microphoneBusy)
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
        return session.capabilities.bridge && !session.bridgeRevoked && session.bridgeReady && session.isShowingAppPage
    }

    func noteChange() { revision &+= 1 }

    /// Shows a company, loading its page if it is not warm, then trims the pool.
    func show(_ company: Company, url: String?, store: WKWebsiteDataStore, capabilities: ServerCapabilities, callCompany: String?) {
        if activeId != company.id { self.session(activeId)?.stopCapture() }
        let session: CompanySession
        // A page whose bridge was revoked is never shown again, even when its server now offers that bridge back;
        // but the page holding the call is kept until the call is released (AppModel.callReleased makes it again).
        if let existing = sessions[company.id],
           company.id == callCompany || (existing.capabilities.samePage(as: capabilities) && !existing.bridgeRevoked)
        {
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
        let hex = String(value, radix: 16)
        let key = "tico.theme.\(companyId)"
        if UserDefaults.standard.string(forKey: key) != hex {
            UserDefaults.standard.set(hex, forKey: key)
        }
    }

    static func forget(_ companyId: String) {
        UserDefaults.standard.removeObject(forKey: "tico.theme.\(companyId)")
    }
}

/// Hosts the active company's web view. Swapping companies swaps the subview; the others stay warm off screen.
/// Takes `activeId` + `revision` instead of storing `WKWebView` strongly in SwiftUI's attribute graph so removed
/// companies release their web view before `WKWebsiteDataStore.remove(forIdentifier:)` runs.
struct CompanyWebContainer: UIViewRepresentable {
    let activeId: String?
    let revision: Int
    let pool: WebViewPool

    func makeUIView(context: Context) -> HostView { HostView() }

    func updateUIView(_ host: HostView, context: Context) {
        _ = activeId
        _ = revision
        host.show(pool.activeWebView)
    }

    final class HostView: UIView {
        private static let switchFadeDuration: TimeInterval = 0.10

        private weak var current: WKWebView?
        private var transitionOverlay: UIView?
        private var transitionToken = 0

        func show(_ webView: WKWebView?) {
            guard current !== webView else { return }
            let previous = current
            let shouldFade = previous != nil && webView != nil && !UIAccessibility.isReduceMotionEnabled && bounds.width > 0 && bounds.height > 0
            // Snapshot what is currently visible before swapping so rapid switches never pop or flash.
            let snapshot = shouldFade ? snapshotView(afterScreenUpdates: false) : nil

            transitionToken &+= 1
            let token = transitionToken
            transitionOverlay?.removeFromSuperview()
            transitionOverlay = nil

            previous?.removeFromSuperview()
            current = webView

            if let webView {
                webView.translatesAutoresizingMaskIntoConstraints = false
                // Pre-size to host bounds before attaching so WebKit avoids a 1-frame zero-rect reflow flash.
                if bounds.width > 0 && bounds.height > 0 { webView.frame = bounds }
                addSubview(webView)
                NSLayoutConstraint.activate([
                    webView.leadingAnchor.constraint(equalTo: leadingAnchor),
                    webView.trailingAnchor.constraint(equalTo: trailingAnchor),
                    webView.topAnchor.constraint(equalTo: topAnchor),
                    webView.bottomAnchor.constraint(equalTo: bottomAnchor),
                ])
                layoutIfNeeded()
            }

            guard let snapshot else { return }
            snapshot.frame = bounds
            snapshot.autoresizingMask = [.flexibleWidth, .flexibleHeight]
            snapshot.isUserInteractionEnabled = false
            addSubview(snapshot)
            transitionOverlay = snapshot
            UIView.animate(
                withDuration: Self.switchFadeDuration,
                delay: 0,
                options: [.curveEaseOut, .allowUserInteraction, .beginFromCurrentState]
            ) {
                snapshot.alpha = 0
            } completion: { [weak self, weak snapshot] _ in
                snapshot?.removeFromSuperview()
                if let self, self.transitionToken == token, self.transitionOverlay === snapshot {
                    self.transitionOverlay = nil
                }
            }
        }
    }
}

/// Takes the grey previous, next and Done bar off the keyboard for this web view's fields, and closes the keyboard on a
/// drag down the page instead, keeping the field's draft unsaved (TicoCore KeyboardBar). WebKit has no setting for the
/// bar: it is the `inputAccessoryView` of WebKit's content view, the fields' first responder. Rather than calling
/// `object_setClass` (which breaks or must bail out when KVO wraps `WKContentView` in `NSKVONotifying_WKContentView`),
/// this swizzles `WKContentView.inputAccessoryView` once and checks a per-`WKWebView` associated flag, calling the
/// original implementation whenever the bar should stay (off-app pages or older servers without `closeKeyboard`).
@MainActor
final class KeyboardControls: NSObject, UIGestureRecognizerDelegate {
    private nonisolated(unsafe) static var hideBarKey: UInt8 = 0
    private static var swizzledClasses: Set<ObjectIdentifier> = []

    private weak var webView: WKWebView?
    private weak var cachedContentView: UIView?
    private var trackingDrag = false
    private var closedThisDrag = false
    private var keyboardTopY: Double?
    private var offApp = false
    private var barHidden = false
    private var probing = false
    private var probeGen = 0
    private nonisolated(unsafe) var observers: [NSObjectProtocol] = []

    init(_ webView: WKWebView) {
        self.webView = webView
        super.init()
        Self.installSwizzleIfNeeded(in: webView)
        let drag = UIPanGestureRecognizer(target: self, action: #selector(dragged(_:)))
        drag.cancelsTouchesInView = false
        drag.delaysTouchesBegan = false
        drag.delaysTouchesEnded = false
        drag.delegate = self
        webView.addGestureRecognizer(drag)
        let center = NotificationCenter.default
        observers.append(
            center.addObserver(forName: UIResponder.keyboardWillShowNotification, object: nil, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated {
                    guard let self, let webView = self.webView, webView.window != nil else { return }
                    self.recheckIfNeeded()
                }
            }
        )
        observers.append(
            center.addObserver(forName: UIResponder.keyboardWillChangeFrameNotification, object: nil, queue: .main) { [weak self] note in
                let frame = note.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? CGRect
                MainActor.assumeIsolated {
                    guard let self, let webView = self.webView, let window = webView.window, let frame else { return }
                    let local = webView.convert(frame, from: window.screen.coordinateSpace)
                    self.keyboardTopY = local.height > 0 && local.minY < webView.bounds.height ? Double(local.minY) : nil
                }
            }
        )
        observers.append(
            center.addObserver(forName: UIResponder.keyboardWillHideNotification, object: nil, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.keyboardTopY = nil }
            }
        )
    }

    deinit {
        for observer in observers { NotificationCenter.default.removeObserver(observer) }
    }

    /// A new app-origin document committed: allow probing again once it loads.
    func onAppCommit() {
        offApp = false
        barHidden = false
        probing = false
        probeGen &+= 1
        if let webView { Self.setBarHidden(false, in: webView) }
    }

    /// Restores the accessory bar immediately when navigating to an auth or off-app page.
    func restoreBar() {
        offApp = true
        barHidden = false
        probing = false
        probeGen &+= 1
        guard let webView else { return }
        Self.setBarHidden(false, in: webView)
    }

    /// A page finished loading: the bar comes off when it can close the keyboard itself, and is back when it cannot.
    func pageLoaded() {
        guard !offApp, let webView else { return }
        probeGen &+= 1
        let gen = probeGen
        probing = true
        webView.evaluateJavaScript(KeyboardBar.probeScript) { [weak self] answer, _ in
            let closes = KeyboardBar.pageCloses(answer)
            MainActor.assumeIsolated {
                guard let self, self.probeGen == gen else { return }
                self.probing = false
                guard !self.offApp, let webView = self.webView else { return }
                self.barHidden = closes
                Self.setBarHidden(closes, in: webView)
            }
        }
    }

    /// Re-probes if an app page has not yet hidden the bar (e.g. `didFinish` fired before module scripts finished).
    func recheckIfNeeded() {
        guard !probing, KeyboardBar.shouldRetryProbe(offApp: offApp, barHidden: barHidden) else { return }
        pageLoaded()
    }

    @objc private func dragged(_ drag: UIPanGestureRecognizer) {
        switch drag.state {
        case .began:
            closedThisDrag = false
            trackingDrag = contentView()?.isFirstResponder == true
        case .changed:
            guard trackingDrag, !closedThisDrag, let webView else { return }
            let moved = drag.translation(in: webView)
            let loc = drag.location(in: webView)
            guard KeyboardBar.closes(dx: Double(moved.x), dy: Double(moved.y)),
                  KeyboardBar.reachesKeyboard(locationY: Double(loc.y), keyboardTopY: keyboardTopY) else { return }
            closedThisDrag = true
            trackingDrag = false
            webView.evaluateJavaScript(KeyboardBar.closeScript, completionHandler: nil)
        default:
            trackingDrag = false
        }
    }

    private func contentView() -> UIView? {
        if let cached = cachedContentView, cached.superview != nil { return cached }
        guard let webView else { return nil }
        let found = Self.contentView(of: webView)
        cachedContentView = found
        return found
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

    /// Updates the per-webView bar flag, ensures `WKContentView.inputAccessoryView` is swizzled once, and reloads input
    /// views if the content view is already first responder.
    private static func setBarHidden(_ hidden: Bool, in webView: WKWebView) {
        let wasHidden = (objc_getAssociatedObject(webView, &hideBarKey) as? NSNumber)?.boolValue == true
        objc_setAssociatedObject(webView, &hideBarKey, hidden ? NSNumber(value: true) : nil, .OBJC_ASSOCIATION_RETAIN_NONATOMIC)
        installSwizzleIfNeeded(in: webView)
        if wasHidden != hidden, let content = contentView(of: webView), content.isFirstResponder {
            content.reloadInputViews()
        }
    }

    /// Swizzles `inputAccessoryView` once on WebKit's real content-view class (`type(of:)` hides KVO subclasses, so
    /// `NSKVONotifying_WKContentView` inherits the swizzle safely without touching `object_setClass`).
    private static func installSwizzleIfNeeded(in webView: WKWebView) {
        guard let content = contentView(of: webView) else { return }
        let cls: AnyClass = type(of: content)
        guard KeyboardBar.canSwizzle(NSStringFromClass(cls)) else { return }
        guard swizzledClasses.insert(ObjectIdentifier(cls)).inserted else { return }
        let getter = #selector(getter: UIResponder.inputAccessoryView)
        guard let method = class_getInstanceMethod(cls, getter) else { return }
        let origIMP = method_getImplementation(method)
        let encoding = method_getTypeEncoding(method)
        typealias Getter = @convention(c) (AnyObject, Selector) -> UIView?
        let orig = unsafeBitCast(origIMP, to: Getter.self)
        let replacement: @convention(block) (AnyObject) -> UIView? = { obj in
            MainActor.assumeIsolated {
                if let view = obj as? UIView, Self.isBarHidden(for: view) {
                    return nil
                }
                return orig(obj, getter)
            }
        }
        let newIMP = imp_implementationWithBlock(unsafeBitCast(replacement, to: AnyObject.self))
        if !class_addMethod(cls, getter, newIMP, encoding) {
            method_setImplementation(method, newIMP)
        }
    }

    private static func isBarHidden(for contentView: UIView) -> Bool {
        var current = contentView.superview
        while let view = current {
            if let webView = view as? WKWebView {
                return (objc_getAssociatedObject(webView, &hideBarKey) as? NSNumber)?.boolValue == true
            }
            current = view.superview
        }
        return false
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
