import Observation
import TicoCore
import UIKit
import WebKit
import WidgetKit

/// The companies list on disk (companies.json in Application Support), and everything that mirrors it: the App Group
/// snapshot the widgets read, the widgets' timelines and the Home Screen Quick Actions.
@MainActor
@Observable
final class CompanyStore {
    static let quickActionOpen = "team.tico.ios.open"
    static let quickActionAdd = "team.tico.ios.add"

    private(set) var model: CompanyStoreModel
    @ObservationIgnored private let fileURL: URL
    @ObservationIgnored private var lastSnapshot: [SnapshotEntry]?

    init(directory: URL = URL.applicationSupportDirectory.appendingPathComponent("Tico", isDirectory: true)) {
        fileURL = directory.appendingPathComponent("companies.json")
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        model = (try? Data(contentsOf: fileURL)).map { CompanyStoreModel.parse($0) } ?? .empty
    }

    var companies: [Company] { model.companies }
    var activeId: String? { model.active }
    var active: Company? { model.company(model.active) }

    func company(_ id: String?) -> Company? { model.company(id) }

    /// A new company's own website data store: cookies, storage and caches no other company shares.
    func dataStore(for company: Company) -> WKWebsiteDataStore {
        WKWebsiteDataStore(forIdentifier: company.storeUUID)
    }

    /// Adds a server (or finds the company it already is) and makes it the active one.
    @discardableResult
    func add(origin: String) -> Company? {
        guard let result = try? model.adding(origin: origin, id: Companies.randomId(), storeUUID: UUID()) else { return nil }
        apply(result.model)
        return result.company
    }

    func activate(_ id: String) {
        apply(model.activating(id).markingShown(id, at: Date().timeIntervalSince1970))
    }

    func reportSelf(_ id: String, info: SelfInfo) {
        let next = model.reportingSelf(id, name: info.name, email: info.email, signedOut: info.signedOut)
        if next != model { apply(next) }
    }

    func setSignedOut(_ id: String, _ signedOut: Bool) {
        let next = model.settingSignedOut(id, signedOut)
        if next != model { apply(next) }
    }

    func setLastUrl(_ id: String, _ url: String) {
        let next = model.settingLastUrl(id, url)
        // The last place is kept quietly: it changes nothing a widget or another page shows.
        if next != model {
            model = next
            save()
        }
    }

    /// Drops the company from the list. The caller has already ended its call and closed its page; its website data
    /// store goes last, once nothing uses it.
    func remove(_ id: String) async {
        guard let company = model.company(id) else { return }
        apply(model.removing(id))
        try? await WKWebsiteDataStore.remove(forIdentifier: company.storeUUID)
    }

    private func apply(_ next: CompanyStoreModel) {
        model = next
        save()
        syncLaunchers()
    }

    private func save() {
        try? model.encoded().write(to: fileURL, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
    }

    /// The widgets' snapshot (names only), their timelines, and the Quick Actions: three recent companies and Add.
    func syncLaunchers() {
        // The widgets redraw only when what they show changed, not on every switch: WidgetKit budgets reloads.
        let entries = AppGroupSnapshot.entries(from: model)
        if entries != lastSnapshot, (try? AppGroupSnapshot.write(entries, to: SharedContainer.directory)) != nil {
            lastSnapshot = entries
            WidgetCenter.shared.reloadAllTimelines()
            TicoShortcuts.updateAppShortcutParameters()
        }
        var items = model.recent(limit: 3).map { company in
            UIApplicationShortcutItem(
                type: Self.quickActionOpen,
                localizedTitle: Companies.displayName(company.name),
                localizedSubtitle: company.signedOut ? "Sign in" : nil,
                icon: UIApplicationShortcutIcon(systemImageName: "building.2"),
                userInfo: ["company": company.id as NSString]
            )
        }
        items.append(UIApplicationShortcutItem(type: Self.quickActionAdd, localizedTitle: "Add company", localizedSubtitle: nil,
                                               icon: UIApplicationShortcutIcon(type: .add), userInfo: nil))
        UIApplication.shared.shortcutItems = items
    }
}
