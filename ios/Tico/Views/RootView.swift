import SwiftUI
import TicoCore

/// The outer chrome: the active company's live page (or Add company when there is none), the "Return to call" pill,
/// and the native sheets. The company menu, switching and every screen stay in the web page.
struct RootView: View {
    @Environment(AppModel.self) private var app
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        ZStack {
            Color(uiColor: app.chromeColor)
                .ignoresSafeArea()
                .animation(reduceMotion ? nil : .easeOut(duration: 0.1), value: app.chromeColor)
            if app.store.companies.isEmpty {
                AddCompanyView(prefill: nil, welcome: true)
            } else {
                // The page lifts its own content over the keyboard (web/src/lib/keyboard.ts): a web view SwiftUI also
                // shrinks would be squeezed twice.
                CompanyWebContainer(activeId: app.pool.activeId, revision: app.pool.revision, pool: app.pool)
                    .ignoresSafeArea(.keyboard)
                if let failure = app.pool.activeFailure {
                    UnreachableView(name: Companies.displayName(app.store.active?.name ?? ""), message: failure) {
                        app.pool.session(app.pool.activeId)?.reload()
                    } switchCompany: {
                        app.sheet = .switcher
                    }
                }
            }
        }
        .overlay(alignment: .top) {
            if let owner = app.calls.ownerCompanyId, owner != app.pool.activeId, let company = app.store.company(owner) {
                ReturnToCallPill(name: Companies.displayName(company.name), startedAt: app.calls.machine.startedAt) {
                    app.show(owner, url: nil)
                }
                .padding(.top, 4)
                .transition(.move(edge: .top).combined(with: .opacity))
            }
        }
        .overlay(alignment: .bottomTrailing) {
            // A server without the bridge has no company menu that knows about the app: a small native way to switch.
            if !app.store.companies.isEmpty && !app.pool.activeHasBridge {
                Button {
                    app.sheet = .switcher
                } label: {
                    Image(systemName: "square.stack")
                        .font(.system(size: 16, weight: .semibold))
                        .frame(width: 44, height: 44)
                        .background(.regularMaterial, in: Circle())
                }
                .accessibilityLabel("Companies")
                .padding(16)
            }
        }
        .animation(.easeInOut(duration: 0.2), value: app.calls.ownerCompanyId != app.pool.activeId)
        .sheet(item: formSheet, onDismiss: sheetDismissed) { sheet in
            sheetView(sheet).environment(app)
        }
        // A shared screen takes the whole screen, with nothing of the page around it to drag it away by mistake.
        .fullScreenCover(isPresented: screenShareShown) {
            ScreenShareSheet().environment(app)
        }
        // While a sheet is up, the sheet asks instead (a view cannot present twice).
        .removalAlert(shown: app.sheet == nil)
        .alert("", isPresented: pageAlertShown, presenting: app.pageAlert) { alert in
            if alert.confirm {
                Button("Cancel", role: .cancel) { alert.complete(false) }
                Button("OK") { alert.complete(true) }
            } else {
                Button("OK") { alert.complete(true) }
            }
        } message: { alert in
            Text(alert.message)
        }
    }

    /// Every native sheet but the shared screen, which is a full-screen cover.
    private var formSheet: Binding<AppSheet?> {
        Binding(get: { app.sheet == .screenShare ? nil : app.sheet }, set: { next in
            if next != nil || app.sheet != .screenShare { app.sheet = next }
        })
    }

    private var screenShareShown: Binding<Bool> {
        Binding(get: { app.sheet == .screenShare }, set: { shown in
            if !shown, app.sheet == .screenShare { app.sheet = nil }
        })
    }

    private var pageAlertShown: Binding<Bool> {
        Binding(get: { app.pageAlert != nil }, set: { if !$0 { app.pageAlert = nil } })
    }

    private func sheetDismissed() {
        if case .failed = app.signIn.flow.phase { app.signIn.dismissError() }
        if let retry = app.pendingSignInRetry {
            app.pendingSignInRetry = nil
            app.signIn.start(companyId: retry.companyId, prompt: retry.prompt)
        }
    }

    @ViewBuilder
    private func sheetView(_ sheet: AppSheet) -> some View {
        switch sheet {
        case let .add(prefill):
            NavigationStack { AddCompanyView(prefill: prefill, welcome: false) }
        case let .cloudPicks(picks):
            CloudPicksConfirmSheet(picks: picks)
        case .switcher:
            CompanySwitcherSheet()
        case let .signInError(companyId, kind, email):
            SignInErrorView(companyId: companyId, kind: kind, rejectedEmail: email)
        case let .googleInfo(companyId):
            CloudflareGoogleInfoSheet(companyId: companyId)
        case let .pinToHome(companyId):
            PinToHomeScreenSheet(companyId: companyId)
        case .screenShare:
            EmptyView()
        }
    }
}
