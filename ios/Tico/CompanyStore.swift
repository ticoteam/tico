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
    @ObservationIgnored private let ioQueue = DispatchQueue(label: "team.tico.ios.store", qos: .utility)
    @ObservationIgnored private var lastSnapshot: [SnapshotEntry]?
    @ObservationIgnored private var lastShortcutKey: [String]?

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

    func activate(_ id: String, syncLaunchersNow: Bool = true) {
        let next = model.activating(id).markingShown(id, at: Date().timeIntervalSince1970)
        apply(next, syncLaunchersNow: syncLaunchersNow)
    }

    @discardableResult
    func reportSelf(_ id: String, info: SelfInfo) -> Bool {
        let next = model.reportingSelf(id, name: info.name, email: info.email, signedOut: info.signedOut)
        guard next != model else { return false }
        apply(next)
        return true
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

    private func apply(_ next: CompanyStoreModel, syncLaunchersNow: Bool = true) {
        model = next
        save()
        if syncLaunchersNow { syncLaunchers() }
    }

    private func save() {
        let data = model.encoded()
        let url = fileURL
        ioQueue.async {
            try? data.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        }
    }

    /// The widgets' snapshot (names only), their timelines, and the Quick Actions: three recent companies and Add.
    func syncLaunchers() {
        // Compare against on-disk bytes off-main so cold launch never burns WidgetKit's daily reload budget or blocks
        // the main thread when the company list is unchanged.
        let entries = AppGroupSnapshot.entries(from: model)
        if entries != lastSnapshot {
            lastSnapshot = entries
            let encoded = AppGroupSnapshot.encode(entries)
            let dir = SharedContainer.directory
            ioQueue.async {
                let target = dir.appendingPathComponent(AppGroupSnapshot.fileName)
                if let existing = try? Data(contentsOf: target), existing == encoded { return }
                guard (try? AppGroupSnapshot.write(entries, to: dir)) != nil else { return }
                Task { @MainActor in
                    WidgetCenter.shared.reloadAllTimelines()
                    TicoShortcuts.updateAppShortcutParameters()
                }
            }
        }
        let recent = model.recent(limit: 3)
        let shortcutKey = recent.map { "\($0.id)|\($0.name)|\($0.signedOut)" }
        if shortcutKey != lastShortcutKey {
            lastShortcutKey = shortcutKey
            var items = recent.map { company in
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
}
