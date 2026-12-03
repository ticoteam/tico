import Foundation

// What the widgets and App Intents read about the companies: a file in the App Group container, written atomically
// on every change. It holds names only: never an origin, an email, a cookie, a token or a count that could go stale.

public struct SnapshotEntry: Codable, Equatable, Hashable, Sendable, Identifiable {
    public let id: String
    public let name: String
    public let initial: String
    /// Tapping it leads to sign-in (the widget shows a quiet "Sign in").
    public let signedOut: Bool
    public let order: Int

    public init(id: String, name: String, initial: String, signedOut: Bool, order: Int) {
        self.id = id
        self.name = name
        self.initial = initial
        self.signedOut = signedOut
        self.order = order
    }
}

public enum AppGroupSnapshot {
    public static let appGroup = "group.team.tico.ios"
    public static let fileName = "companies-snapshot.json"
    static let maxEntries = 50
    static let nameLimit = 80

    /// The snapshot of a companies list, in its order.
    public static func entries(from model: CompanyStoreModel) -> [SnapshotEntry] {
        model.companies.prefix(maxEntries).enumerated().map { index, company in
            let name = String(Companies.displayName(company.name).prefix(nameLimit))
            return SnapshotEntry(id: company.id, name: name, initial: initial(of: name), signedOut: company.signedOut, order: index)
        }
    }

    /// The first letter of a name, upper case; "C" for one with no letter or digit.
    public static func initial(of name: String) -> String {
        guard let first = name.first(where: { $0.isLetter || $0.isNumber }) else { return "C" }
        return String(first).uppercased()
    }

    public static func encode(_ entries: [SnapshotEntry]) -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        return (try? encoder.encode(entries)) ?? Data("[]".utf8)
    }

    /// Reads a snapshot. Anything that is not one (another version's file, a torn write) reads as no companies, and an
    /// entry with a bad id is dropped, so a widget can only ever link to a well-formed `tico://open?company=`.
    public static func decode(_ data: Data) -> [SnapshotEntry] {
        guard let entries = try? JSONDecoder().decode([SnapshotEntry].self, from: data) else { return [] }
        var seen = Set<String>()
        return entries.filter { Companies.isValidId($0.id) && seen.insert($0.id).inserted }
            .prefix(maxEntries)
            .map { SnapshotEntry(id: $0.id, name: String($0.name.prefix(nameLimit)), initial: String($0.initial.prefix(2)), signedOut: $0.signedOut, order: $0.order) }
            .sorted { $0.order < $1.order }
    }

    /// Writes the snapshot into `directory` in one step: a reader sees the old file or the new one, never half.
    @discardableResult
    public static func write(_ entries: [SnapshotEntry], to directory: URL) throws -> URL {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let url = directory.appendingPathComponent(fileName)
        try encode(entries).write(to: url, options: [.atomic])
        return url
    }

    public static func read(from directory: URL) -> [SnapshotEntry] {
        guard let data = try? Data(contentsOf: directory.appendingPathComponent(fileName)) else { return [] }
        return decode(data)
    }
}
