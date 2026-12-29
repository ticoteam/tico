import TicoCore
import UIKit

/// Every way into a company goes through here: tico:// links (`open?company=`, `open?u=`, the desktop's
/// `tico://<path>`), the widgets, the Quick Actions and OpenCompanyIntent (1×1 Home Screen Shortcuts, Siri,
/// Spotlight). One set of rules (TicoCore DeepLinks): a company that is gone opens the switcher, never a ghost page.
@MainActor
final class LauncherRouter {
    private var pending: [DeepLink] = []
    private var ready = false

    func handle(url: URL) {
        let app = AppModel.shared
        guard let link = DeepLinks.parse(url.absoluteString, companies: app.store.model.addresses, activeId: app.store.activeId) else { return }
        route(link)
    }

    func openCompany(_ id: String) {
        let app = AppModel.shared
        let link = DeepLinks.parse(DeepLinks.companyLink(id), companies: app.store.model.addresses, activeId: app.store.activeId) ?? .switcher
        route(link)
    }

    /// A Quick Action from the Home Screen icon.
    @discardableResult
    func handle(shortcut: UIApplicationShortcutItem) -> Bool {
        switch shortcut.type {
        case CompanyStore.quickActionOpen:
            guard let id = shortcut.userInfo?["company"] as? String else {
                route(.switcher)
                return true
            }
            openCompany(id)
        case CompanyStore.quickActionAdd:
            route(.add(server: ""))
        default:
            return false
        }
        return true
    }

    /// The UI is up: links that arrived during launch go now.
    func markReady() {
        ready = true
        let queued = pending
        pending = []
        queued.forEach(route)
    }

    func route(_ link: DeepLink) {
        guard ready else {
            pending.append(link)
            return
        }
        let app = AppModel.shared
        switch link {
        case let .open(id, url):
            app.sheet = nil
            app.show(id, url: url)
        case let .add(server):
            app.sheet = .add(prefill: server.isEmpty ? nil : server)
        case .switcher:
            app.sheet = app.store.companies.isEmpty ? .add(prefill: nil) : .switcher
        case .focus:
            break
        }
    }
}
