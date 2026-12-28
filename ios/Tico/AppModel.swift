import Observation
import TicoCore
import UIKit

/// What the outer SwiftUI chrome shows over the page.
enum AppSheet: Identifiable, Equatable {
    case add(prefill: String?)
    case cloudPicks(Picks)
    case switcher
    case signInError(companyId: String, kind: SignInErrorKind, email: String?)
    case googleInfo(companyId: String)
    case pinToHome(companyId: String)
    case screenShare

    var id: String {
        switch self {
        case let .add(prefill): "add-\(prefill ?? "")"
        case let .cloudPicks(picks): "picks-\(picks.servers.joined(separator: ","))"
        case .switcher: "switcher"
        case let .signInError(id, kind, email): "signin-\(id)-\(kind.rawValue)-\(email ?? "")"
        case let .googleInfo(id): "google-\(id)"
        case let .pinToHome(id): "pin-\(id)"
        case .screenShare: "screen"
        }
    }
}

/// A page's alert() or confirm(), drawn natively. WebKit requires its completion handler to run exactly once.
struct PageAlert: Identifiable {
    let id = UUID()
    let message: String
    let confirm: Bool
    private let reply: Reply

    init(message: String, confirm: Bool, completion: @escaping @MainActor @Sendable (Bool) -> Void) {
        self.message = message
        self.confirm = confirm
        reply = Reply(completion)
    }

    /// Answers the page; any later answer is ignored.
    @MainActor
    func complete(_ ok: Bool) { reply.run(ok) }

    private final class Reply {
        private var completion: (@MainActor @Sendable (Bool) -> Void)?
        init(_ completion: @escaping @MainActor @Sendable (Bool) -> Void) { self.completion = completion }

        @MainActor
        func run(_ ok: Bool) {
            let completion = self.completion
            self.completion = nil
            completion?(ok)
        }

        deinit {
            guard let completion else { return }
            Task { @MainActor in completion(false) }
        }
    }
}

/// The app: the companies, their pages, the call, sign-in and the launchers, and the one place the page's bridge
/// messages are handled.
@MainActor
@Observable
final class AppModel {
    static let shared = AppModel()

    let store = CompanyStore()
    let probe = HealthProbe()
    let pool = WebViewPool()
    let calls = CallManager()
    let signIn = PortalSignIn()
    let router = LauncherRouter()

    var sheet: AppSheet?
    var chromeColor: UIColor = .systemBackground
    /// A company the person asked to remove: the confirmation is up.
    var pendingRemoval: Company?
    var pageAlert: PageAlert?
    /// Queued by SignInErrorView before dismissing its sheet so ASWebAuthenticationSession starts after UIKit finishes dismissing.
    @ObservationIgnored var pendingSignInRetry: (companyId: String, prompt: String?)?
    @ObservationIgnored private var launched = false
    @ObservationIgnored private var healthGate = HealthRefreshGate()

    private init() {}

    // MARK: Lifecycle

    func launch() {
        guard !launched else { return }
        launched = true
        // Create and start loading the active WKWebView first so cold launch reaches first paint without waiting
        // on App Group/WidgetKit sync, Live Activity cleanup, or temp-download sweeps.
        if let active = store.activeId { show(active, url: nil, syncLaunchersNow: false) }
        router.markReady()
        askServers(force: true)
        Task { @MainActor in
            await Task.yield()
            store.syncLaunchers()
            calls.sweepOrphanActivities()
            CompanySession.sweepTemporaryDownloads()
        }
    }

    /// Entering background: pause call-level timers and release inactive warm WebViews to stay well below Jetsam limits.
    func background() {
        guard launched else { return }
        calls.appBackgrounded()
        pool.memoryWarning()
    }

    /// Back in the foreground: ask each server again (at most once a minute); a page whose server now offers more (or
    /// less) loads again.
    func foreground() {
        guard launched else { return }
        if let active = pool.session(pool.activeId) {
            if active.needsReloadOnForeground {
                active.reload()
            } else {
                active.wake()
            }
        }
        calls.appVisibilityChanged()
        askServers(force: false)
    }

    /// Active again without having been in the background (Control Center, a system alert): a page that needs it
    /// loads again, and call state held back while the app was inactive reaches the page, with level metering resumed.
    func reactivated() {
        guard launched else { return }
        if let active = pool.session(pool.activeId), active.needsReloadOnForeground { active.reload() }
        calls.appVisibilityChanged()
    }

    private func askServers(force: Bool) {
        guard healthGate.allow(at: Date().timeIntervalSince1970, force: force) else { return }
        Task { await refreshCapabilities() }
    }

    func memoryWarning() {
        pool.memoryWarning()
    }

    /// A server that withdrew its bridge (or now expects another version of it) stops talking to its page at once,
    /// warm in the background or holding the call: the page's calls are refused and nothing more is pushed to it. Its
    /// page is made again with what the server now offers when it is on screen and holds no call, else later
    /// (`show`, `callReleased`).
    private func refreshCapabilities() async {
        let companies = store.companies
        // Every server at once: one slow or unreachable server does not hold up the others' answers.
        await withTaskGroup(of: Void.self) { group in
            for company in companies {
                group.addTask { @MainActor in await self.probe.refresh(company) }
            }
        }
        for company in companies {
            guard let session = pool.session(company.id), pageOutdated(session) else { continue }
            if session.capabilities.nativeBridge != probe.caps(company.id).nativeBridge { session.revokeBridge() }
            rebuildIfIdle(company.id)
        }
    }

    /// The page was made for other capabilities than its server's now.
    private func pageOutdated(_ session: CompanySession) -> Bool {
        !session.capabilities.samePage(as: probe.caps(session.companyId))
    }

    private func rebuildIfIdle(_ companyId: String) {
        guard companyId == pool.activeId, calls.ownerCompanyId != companyId, let session = pool.session(companyId), pageOutdated(session) else { return }
        show(companyId, url: nil)
    }

    /// A call was released: a page it kept from being made again is made again now.
    func callReleased(_ companyId: String) {
        rebuildIfIdle(companyId)
    }

    // MARK: Companies

    func show(_ id: String, url: String?, syncLaunchersNow: Bool = true) {
        guard let company = store.company(id) else {
            sheet = .switcher
            return
        }
        let wasLoaded = pool.session(id)?.isLoaded == true
        store.activate(id, syncLaunchersNow: syncLaunchersNow)
        pool.show(company, url: url, store: store.dataStore(for: company), capabilities: probe.caps(id), callCompany: calls.ownerCompanyId)
        if wasLoaded { pool.session(id)?.wake() }
        chromeColor = ThemeColors.color(for: id)
        calls.appVisibilityChanged()
        pushCompanies()
        signIn.companyShown(id)
    }

    enum AddResult {
        case added(Company)
        case failed(String)
        case cancelled
    }

    /// Checks an address as a Tico server (following a domain alias to its canonical origin) and adds it. An add
    /// cancelled while its server was asked saves nothing.
    func addServer(_ raw: String) async -> AddResult {
        guard let origin = Address.check(raw).origin else {
            if case let .error(message) = Address.check(raw) { return .failed(message) }
            return .failed("Enter a server address.")
        }
        let probe = await self.probe.probe(origin)
        if Task.isCancelled { return .cancelled }
        let caps: ServerCapabilities
        switch probe.result {
        case let .failure(message): return .failed(message)
        case .accessLogin: caps = .none
        case let .tico(found): caps = found
        }
        guard let company = store.add(origin: probe.origin) else { return .failed("Could not add \(Address.hostOf(probe.origin)).") }
        self.probe.remember(company.id, caps)
        return .added(company)
    }

    func addServer(_ raw: String, show: Bool) async -> Company? {
        guard case let .added(company) = await addServer(raw) else { return nil }
        if show { self.show(company.id, url: nil) }
        return company
    }

    func requestRemove(_ id: String) {
        pendingRemoval = store.company(id)
    }

    /// Removes a company the person confirmed: its sign-ins/calls end, its page closes, then its data store is deleted.
    func remove(_ id: String) async {
        signIn.cancelCompany(id)
        await calls.endIfOwned(by: id)
        pool.tearDown(id)
        probe.forget(id)
        ThemeColors.forget(id)
        // Let SwiftUI drop the old view hierarchy reference before WebKit removes the website data store.
        await Task.yield()
        try? await Task.sleep(for: .milliseconds(50))
        await store.remove(id)
        if let next = store.activeId { show(next, url: nil) } else { chromeColor = .systemBackground }
        pushCompanies()
    }

    func refs(for companyId: String) -> [[String: Any]] {
        let refs = store.model.companyRefs(for: companyId) { [store] id in (signedOut: store.company(id)?.signedOut ?? true, needs: 0) }
        guard let data = try? JSONEncoder().encode(refs), let json = try? JSONSerialization.jsonObject(with: data) as? [[String: Any]] else { return [] }
        return json
    }

    /// Every loaded page hears the new list (`tico.companies.onChange`), each with only its own entry in full.
    func pushCompanies() {
        pool.pushAll("companies") { [unowned self] session in refs(for: session.companyId) }
    }

    // MARK: Pages

    func pageAttached(_ session: CompanySession) {
        calls.pageAttached(session.companyId)
    }

    func themeChanged(_ companyId: String, _ color: UIColor) {
        if companyId == pool.activeId { chromeColor = color }
    }

    /// Applies what the navigation rules decided for a page.
    func apply(_ decision: NavDecision, from session: CompanySession) {
        switch decision {
        case let .switchTo(id, url):
            show(id, url: url)
        case let .external(url):
            ExternalLinks.open(url)
        case let .nativeSignIn(url):
            signIn.start(companyId: session.companyId, prompt: NativeSignIn.prompt(fromLoginURL: url), next: NativeSignIn.next(fromLoginURL: url))
        case .explainGoogle:
            sheet = .googleInfo(companyId: session.companyId)
        case .stay, .signIn, .block:
            break
        }
    }

    /// A dialog that arrives while another is up answers the earlier one first (Cancel for a confirm), so its page
    /// is never left waiting on a handler that would otherwise never run.
    func presentAlert(message: String, confirm: Bool, completion: @escaping @MainActor @Sendable (Bool) -> Void) {
        let previous = pageAlert
        pageAlert = nil
        previous?.complete(false)
        pageAlert = PageAlert(message: String(message.prefix(1000)), confirm: confirm, completion: completion)
    }

    // MARK: Bridge

    /// One bridge message from a page the Bridge already checked (main frame, canonical origin, current document).
    func handleBridge(op: String, args: Any?, from session: CompanySession) async throws -> Any? {
        let me = session.companyId
        let dict = args as? [String: Any]
        switch op {
        case "companies.list":
            return refs(for: me)
        case "companies.switchTo":
            let id = try BridgeArgs.companyId(dict?["id"])
            guard let target = store.company(id) else { throw BadArgument("company") }
            let url = try BridgeArgs.switchURL(dict?["url"], callerId: me, targetId: id, origin: target.origin)
            show(id, url: url)
        case "companies.add":
            sheet = .add(prefill: try BridgeArgs.serverPrefill(dict?["server"]))
        case "companies.remove":
            requestRemove(try BridgeArgs.companyId(dict?["id"]))
        case "companies.reportSelf":
            let info = try BridgeArgs.selfInfo(args)
            let changed = store.reportSelf(me, info: info)
            signIn.reportSelf(companyId: me, signedOut: info.signedOut)
            session.recheckKeyboardBar()
            if changed { pushCompanies() }
        case "setBadge":
            // Counts on the icon wait for push notifications; the count is checked and dropped.
            _ = try BridgeArgs.count(args)
        case "reportCall":
            _ = try BridgeArgs.bool(args)
        case "signingOut":
            session.stopCapture()
            await calls.endIfOwned(by: me)
            store.setSignedOut(me, true)
            pushCompanies()
        case "setFilesOrigin":
            session.filesOrigin = try BridgeArgs.filesOrigin(args, companyOrigin: session.origin)
        case "calls.liveMicrophone":
            if try BridgeArgs.bool(args) { return session.beginLiveMicrophone() }
            session.stopCapture()
            return true
        case "calls.join":
            let join = try BridgeArgs.callJoin(args)
            try await calls.join(from: session, join)
        case "calls.leave":
            await calls.leave(companyId: me)
        case "calls.setMuted":
            let on = try BridgeArgs.bool(args)
            if calls.ownerCompanyId == me { try await calls.setMuted(on) }
        case "calls.showRoutes":
            if calls.ownerCompanyId == me { calls.showRoutes() }
        case "calls.showScreen":
            if calls.ownerCompanyId == me { calls.showScreen() }
        case "calls.watchLevels":
            let on = try BridgeArgs.bool(args)
            if calls.ownerCompanyId == me { calls.watchLevels(on) }
        case "calls.current":
            return calls.current(for: me)
        case "haptic":
            Haptics.play(try BridgeArgs.haptic(args))
        default:
            throw BadArgument("operation")
        }
        return nil
    }
}
