import AuthenticationServices
import Observation
import os
import TicoCore
import UIKit

/// Sign-in through the system sheet (ASWebAuthenticationSession), which shares Safari's sign-ins and is the only place
/// Google allows. Two uses:
/// - the Tico Cloud picker: app.tico.dev lists the person's companies and ends on `/desktop/orgs/done` (an `.https`
///   callback on app.tico.dev); the picks are confirmed natively, then Company 1 signs in at once and the others on
///   their first switch, so no burst of system alerts;
/// - a company's own PKCE sign-in (TicoCore SignInFlow): `/auth/login?next=tico://signin&code_challenge=…`, then
///   POST /auth/session with the code, the verifier and the page it was for (`next`) inside that company's own web
///   view, confirmed only when the page reports a signed-in person within 35 s of loading (the POST itself has 45 s);
///   else that session is signed out.
@MainActor
@Observable
final class PortalSignIn: NSObject, ASWebAuthenticationPresentationContextProviding {
    private(set) var flow = SignInFlow()
    @ObservationIgnored private var sheet: ASWebAuthenticationSession?
    @ObservationIgnored private var sheetToken = 0
    @ObservationIgnored private var pickerSheet: ASWebAuthenticationSession?
    @ObservationIgnored private var pickerToken = 0
    @ObservationIgnored private var timer: Task<Void, Never>?
    /// The sheet waiting for the system sign-in sheet to leave; a newer one replaces it.
    @ObservationIgnored private var pendingSheet: (next: AppSheet, task: Task<Void, Never>)?
    /// Sign-outs under way, each in its company's own website data store, tagged with its company ID.
    @ObservationIgnored private var revokers: [ObjectIdentifier: (companyId: String, revoker: SessionRevoker)] = [:]
    /// Cloud companies picked but not yet signed in, tagged with the Cloud picker generation they came from. If the
    /// user switches Cloud accounts before opening a lazy company, it asks for `prompt=select_account` directly.
    private(set) var lazy: [String: Int] = [:]
    @ObservationIgnored private var pickerGeneration = 0

    let portal = Portal.origin(env: ProcessInfo.processInfo.environment["TICO_PORTAL_URL"])
    @ObservationIgnored private let log = Logger(subsystem: "team.tico.ios", category: "sign-in")

    // MARK: Cloud picker

    func startCloudPicker(switchAccount: Bool = false) {
        guard pickerSheet == nil,
              let url = URL(string: switchAccount ? Portal.switchAccountPage(portal) : Portal.page(portal)),
              let host = WebURL(portal)?.host
        else { return }
        pickerToken += 1
        let token = pickerToken
        let session = ASWebAuthenticationSession(url: url, callback: .https(host: host, path: Portal.donePath)) { [weak self] callback, _ in
            Task { @MainActor in
                guard let self else { return }
                if self.pickerToken == token { self.pickerSheet = nil }
                guard let callback, let picks = Portal.parsePicks(self.portal, callback.absoluteString), !picks.servers.isEmpty else { return }
                self.presentSheetAfterAuth(.cloudPicks(picks))
            }
        }
        session.presentationContextProvider = self
        session.prefersEphemeralWebBrowserSession = false
        pickerSheet = session
        Task { @MainActor [weak self] in
            guard let self else { return }
            await self.waitForDismissalIfNeeded()
            guard self.pickerSheet === session else { return }
            if !session.start() { self.pickerSheet = nil }
        }
    }

    /// The person confirmed the picks: each server is checked and added while the confirmation sheet stays up, then
    /// `dismissSheet` closes the sheet before Company 1 signs in now and the rest wait. Returns true if at least one
    /// company was added.
    func addPicks(_ picks: Picks, dismissSheet: @MainActor () -> Void = {}) async -> Bool {
        let app = AppModel.shared
        // Every server at once (each ask times out after 8 s, HealthProbe), kept in the order they were picked.
        let results = await withTaskGroup(of: (Int, Company?).self) { group in
            for (index, server) in picks.servers.enumerated() {
                group.addTask { @MainActor in (index, await app.addServer(server, show: false)) }
            }
            var found: [Int: Company] = [:]
            for await (index, company) in group { found[index] = company }
            return found
        }
        var added: [Company] = []
        for index in picks.servers.indices {
            if let company = results[index], !added.contains(where: { $0.id == company.id }) { added.append(company) }
        }
        guard let first = added.first else { return false }
        pickerGeneration += 1
        let gen = pickerGeneration
        lazy.removeValue(forKey: first.id)
        for company in added.dropFirst() where company.signedOut {
            lazy[company.id] = gen
        }
        dismissSheet()
        await waitForDismissalIfNeeded()
        app.show(first.id, url: nil)
        if first.signedOut, app.probe.caps(first.id).nativeSignIn { start(companyId: first.id, prompt: nil) }
        return true
    }

    /// A company shown for the first time since it was picked signs in now, with one tap on the system's prompt.
    func companyShown(_ id: String) {
        guard let gen = lazy.removeValue(forKey: id), AppModel.shared.store.company(id)?.signedOut == true, AppModel.shared.probe.caps(id).nativeSignIn else { return }
        start(companyId: id, prompt: gen == pickerGeneration ? nil : "select_account")
    }

    // MARK: A company's PKCE sign-in

    /// `next`: the page the intercepted /auth/login was for, where the company's page lands once signed in.
    func start(companyId: String, prompt: String?, next: String? = nil) {
        run(flow.handle(.start(companyId: companyId, prompt: prompt, next: next)))
    }

    /// The page reported who is signed in (`tico.companies.reportSelf`).
    func reportSelf(companyId: String, signedOut: Bool) {
        run(flow.handle(.reportSelf(companyId: companyId, signedOut: signedOut)))
    }

    /// The POST /auth/session load of attempt `gen` finished in the company's web view.
    func sessionLoaded(authGen gen: Int) {
        run(flow.handle(.sessionLoaded(authGen: gen)))
    }

    /// The POST /auth/session load of attempt `gen` failed, terminated, or redirected away before finishing.
    func sessionFailed(authGen gen: Int) {
        run(flow.handle(.sessionFailed(authGen: gen)))
    }

    /// Cancels any in-flight sign-in, pending lazy sign-in, or active revoker for a company being removed.
    func cancelCompany(_ companyId: String) {
        lazy.removeValue(forKey: companyId)
        if case let .signInError(id, _, _)? = pendingSheet?.next, id == companyId {
            pendingSheet?.task.cancel()
            pendingSheet = nil
        }
        if flow.companyId == companyId {
            timer?.cancel()
            run(flow.handle(.cancelCompany(companyId)))
        }
        let matching = revokers.filter { $0.value.companyId == companyId }
        for (key, entry) in matching {
            revokers.removeValue(forKey: key)
            entry.revoker.cancel()
        }
    }

    func dismissError() {
        run(flow.handle(.dismissError))
    }

    private func run(_ effects: [SignInFlow.Effect]) {
        let app = AppModel.shared
        for effect in effects {
            switch effect {
            case let .openSheet(companyId, challenge, prompt, gen):
                openSheet(companyId: companyId, challenge: challenge, prompt: prompt, gen: gen)
            case .closeSheet:
                sheet?.cancel()
                sheet = nil
            case let .postSession(companyId, code, verifier, next, gen):
                postSession(companyId: companyId, code: code, verifier: verifier, next: next, gen: gen)
            case let .startTimer(gen, seconds):
                timer?.cancel()
                timer = Task { @MainActor [weak self] in
                    try? await Task.sleep(for: .seconds(seconds))
                    guard !Task.isCancelled, let self else { return }
                    let effects = self.flow.handle(.timeout(authGen: gen))
                    if !effects.isEmpty { self.log.error("sign-in timed out after \(seconds, privacy: .public) s") }
                    self.run(effects)
                }
            case let .revoke(companyId):
                revoke(companyId)
            case let .showError(companyId, kind, email):
                timer?.cancel()
                presentSheetAfterAuth(.signInError(companyId: companyId, kind: kind, email: email))
            case let .signedIn(companyId):
                timer?.cancel()
                app.pool.session(companyId)?.clearSignInLoad()
                app.store.setSignedOut(companyId, false)
            }
        }
    }

    private func openSheet(companyId: String, challenge: String, prompt: String?, gen: Int) {
        guard let company = AppModel.shared.store.company(companyId),
              let url = URL(string: NativeSignIn.loginURL(origin: company.origin, challenge: challenge, prompt: prompt))
        else {
            run(flow.handle(.callback(.invalid, authGen: gen)))
            return
        }
        sheetToken += 1
        let token = sheetToken
        let session = ASWebAuthenticationSession(url: url, callback: .customScheme(NativeSignIn.callbackScheme)) { [weak self] callback, error in
            Task { @MainActor in
                guard let self else { return }
                if self.sheetToken == token { self.sheet = nil }
                if let callback {
                    self.run(self.flow.handle(.callback(NativeSignIn.parseCallback(callback.absoluteString), authGen: gen)))
                } else if (error as? ASWebAuthenticationSessionError)?.code == .canceledLogin {
                    self.run(self.flow.handle(.sheetCancelled(authGen: gen)))
                    AppModel.shared.pool.session(companyId)?.markSignInCancelled()
                } else {
                    self.run(self.flow.handle(.callback(.error(.unavailable), authGen: gen)))
                }
            }
        }
        session.presentationContextProvider = self
        // Keep Safari's Google/Microsoft accounts available for 1-tap switching on `select_account`; reserve ephemeral
        // (zero-cookie) sessions for explicit `prompt=login` ("Private sign-in").
        session.prefersEphemeralWebBrowserSession = prompt == "login"
        sheet = session
        Task { @MainActor [weak self] in
            guard let self else { return }
            await self.waitForDismissalIfNeeded()
            guard self.flow.authGen == gen, self.flow.phase == .sheet else { return }
            guard self.sheet === session else {
                self.run(self.flow.handle(.sheetCancelled(authGen: gen)))
                return
            }
            if !session.start() {
                self.sheet = nil
                self.run(self.flow.handle(.sheetCancelled(authGen: gen)))
                AppModel.shared.pool.session(companyId)?.markSignInCancelled()
            }
        }
    }

    /// Waits for ASWebAuthenticationSession's Safari modal to finish dismissing before presenting a SwiftUI sheet,
    /// so UIKit never drops `.signInError` or `.cloudPicks` while a presentation is still winding down.
    /// Only the newest waits, and it never covers a sheet opened or closed while it waited.
    private func presentSheetAfterAuth(_ next: AppSheet) {
        pendingSheet?.task.cancel()
        let shown = AppModel.shared.sheet
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            await self.waitForDismissalIfNeeded()
            // Give UIKit one extra beat after SFAuthenticationViewController leaves the hierarchy.
            try? await Task.sleep(for: .milliseconds(100))
            guard !Task.isCancelled else { return }
            self.pendingSheet = nil
            let app = AppModel.shared
            guard app.sheet == shown else { return }
            if case let .signInError(companyId, _, _) = next, app.store.company(companyId) == nil { return }
            app.sheet = next
        }
        pendingSheet = (next, task)
    }

    /// Waits briefly if a SwiftUI sheet or system Safari auth sheet is mid-dismissal so neither ASWebAuthenticationSession
    /// nor SwiftUI `.sheet` races UIKit's modal transition.
    private func waitForDismissalIfNeeded() async {
        for _ in 0 ..< 24 {
            guard var top = UIApplication.shared.keyWindow?.rootViewController?.presentedViewController else { return }
            while let next = top.presentedViewController { top = next }
            let name = String(describing: type(of: top))
            let isAuthModal = name.contains("Authentication") || name.contains("Safari") || name.contains("SFSafari")
            if !top.isBeingDismissed && !isAuthModal { return }
            try? await Task.sleep(for: .milliseconds(50))
        }
    }

    /// Signs the session out where it was set: the server's GET /api/v2/logout in that company's own website data
    /// store, from a view of its own, so it runs whether the company's page is loaded, unloaded or showing another
    /// company.
    private func revoke(_ companyId: String) {
        let app = AppModel.shared
        guard let company = app.store.company(companyId), let url = URL(string: company.origin + NativeSignIn.logoutPath) else { return }
        let revoker = SessionRevoker(origin: company.origin, store: app.store.dataStore(for: company))
        let key = ObjectIdentifier(revoker)
        revokers[key] = (companyId: companyId, revoker: revoker)
        revoker.start(url) { [weak self] in self?.revokers[key] = nil }
    }

    /// The code goes to the server from inside the company's own web view, so the cookie lands in that view's store.
    private func postSession(companyId: String, code: String, verifier: String, next: String?, gen: Int) {
        let app = AppModel.shared
        guard let company = app.store.company(companyId),
              let request = NativeSignIn.sessionRequest(origin: company.origin, code: code, verifier: verifier, next: next)
        else {
            sessionFailed(authGen: gen)
            return
        }
        app.show(companyId, url: nil)
        guard let session = app.pool.session(companyId) else {
            sessionFailed(authGen: gen)
            return
        }
        session.load(request, finished: { [weak self] in
            self?.sessionLoaded(authGen: gen)
        }, failed: { [weak self] in
            self?.sessionFailed(authGen: gen)
        })
    }

    nonisolated func presentationAnchor(for session: ASWebAuthenticationSession) -> ASPresentationAnchor {
        MainActor.assumeIsolated { UIApplication.shared.keyWindow ?? ASPresentationAnchor() }
    }
}
