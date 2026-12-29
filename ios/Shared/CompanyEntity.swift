import AppIntents
import TicoCore

/// A company as Shortcuts, Siri, Spotlight and the widgets see it: its id and its name, from the App Group snapshot.
struct CompanyEntity: AppEntity, Identifiable, Hashable {
    static let typeDisplayRepresentation = TypeDisplayRepresentation(name: "Company")
    static let defaultQuery = CompanyEntityQuery()

    let id: String
    let name: String
    let initial: String
    let signedOut: Bool

    init(_ entry: SnapshotEntry) {
        id = entry.id
        name = entry.name
        initial = entry.initial
        signedOut = entry.signedOut
    }

    var displayRepresentation: DisplayRepresentation {
        DisplayRepresentation(title: "\(name)")
    }
}

struct CompanyEntityQuery: EntityQuery, EntityStringQuery {
    func entities(for identifiers: [CompanyEntity.ID]) async throws -> [CompanyEntity] {
        let all = SharedContainer.readSnapshot()
        return identifiers.compactMap { id in all.first { $0.id == id }.map(CompanyEntity.init) }
    }

    func entities(matching string: String) async throws -> [CompanyEntity] {
        SharedContainer.readSnapshot().filter { $0.name.localizedCaseInsensitiveContains(string) }.map(CompanyEntity.init)
    }

    func suggestedEntities() async throws -> [CompanyEntity] {
        SharedContainer.readSnapshot().map(CompanyEntity.init)
    }
}
