import Foundation
import TicoCore

/// Where the app and its widgets share the companies snapshot: the App Group container. A build with no App Group
/// (an unsigned simulator build) falls back to the app's own Application Support, so the app still runs; its widgets
/// then show no companies.
enum SharedContainer {
    static var directory: URL {
        if let group = FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: AppGroupSnapshot.appGroup) {
            return group.appendingPathComponent("Library/Application Support/Tico", isDirectory: true)
        }
        return URL.applicationSupportDirectory.appendingPathComponent("Tico/Shared", isDirectory: true)
    }

    static func readSnapshot() -> [SnapshotEntry] {
        AppGroupSnapshot.read(from: directory)
    }
}
