import MetricKit
import os
import SwiftUI
import TicoCore
import UIKit

@main
struct TicoApp: App {
    @UIApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @Environment(\.scenePhase) private var phase
    @State private var app = AppModel.shared
    @State private var wasBackground = false

    var body: some Scene {
        WindowGroup {
            RootView()
                .environment(app)
                .onOpenURL { app.router.handle(url: $0) }
                .onAppear { app.launch() }
        }
        .onChange(of: phase) { _, now in
            if now == .background {
                wasBackground = true
                app.background()
            } else if now == .active {
                if wasBackground {
                    wasBackground = false
                    app.foreground()
                } else if let active = app.pool.session(app.pool.activeId), active.needsReloadOnForeground {
                    active.reload()
                }
            }
        }
    }
}

final class AppDelegate: NSObject, UIApplicationDelegate {
    func application(_ application: UIApplication, didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        NotificationCenter.default.addObserver(forName: UIApplication.didReceiveMemoryWarningNotification, object: nil, queue: .main) { _ in
            MainActor.assumeIsolated { AppModel.shared.memoryWarning() }
        }
        MXMetricManager.shared.add(MetricReports.shared)
        return true
    }

    func application(_ application: UIApplication, configurationForConnecting session: UISceneSession,
                     options: UIScene.ConnectionOptions) -> UISceneConfiguration
    {
        let config = UISceneConfiguration(name: nil, sessionRole: session.role)
        config.delegateClass = SceneDelegate.self
        return config
    }
}

/// Quick Actions arrive through the scene: at launch in its connection options, later as an action.
final class SceneDelegate: NSObject, UIWindowSceneDelegate {
    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options: UIScene.ConnectionOptions) {
        // URLs at cold launch are delivered to SwiftUI's `.onOpenURL`; only Quick Actions come through SceneDelegate.
        let item = options.shortcutItem
        MainActor.assumeIsolated {
            if let item { _ = AppModel.shared.router.handle(shortcut: item) }
        }
    }

    func windowScene(_ windowScene: UIWindowScene, performActionFor shortcutItem: UIApplicationShortcutItem,
                     completionHandler: @escaping (Bool) -> Void)
    {
        let handled = MainActor.assumeIsolated { AppModel.shared.router.handle(shortcut: shortcutItem) }
        completionHandler(handled)
    }
}

/// What iOS measured of the app on this device (crashes, hangs, launch time), into the device's log under
/// team.tico.ios, where a TestFlight tester's sysdiagnose carries it. Nothing leaves the phone.
final class MetricReports: NSObject, MXMetricManagerSubscriber, Sendable {
    static let shared = MetricReports()
    private let log = Logger(subsystem: "team.tico.ios", category: "metrics")

    func didReceive(_ payloads: [MXMetricPayload]) {
        log.notice("metric reports: \(payloads.count, privacy: .public)")
    }

    func didReceive(_ payloads: [MXDiagnosticPayload]) {
        for payload in payloads {
            log.error("""
            diagnostics: crashes \(payload.crashDiagnostics?.count ?? 0, privacy: .public), \
            hangs \(payload.hangDiagnostics?.count ?? 0, privacy: .public), \
            disk writes \(payload.diskWriteExceptionDiagnostics?.count ?? 0, privacy: .public)
            """)
        }
    }
}
