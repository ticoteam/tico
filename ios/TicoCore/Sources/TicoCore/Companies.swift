import Foundation

// The companies list, companies.json (desktop/src/main/companies.ts): which servers this app opens, which is on
// screen, and what is kept for each. Each company keeps its own website data store, named by `storeUUID`
// (WKWebsiteDataStore(forIdentifier:)), so no company ever sees another's cookies. Pure values; CompanyStore in the
// app does the reading and writing.

public struct Company: Codable, Equatable, Sendable, Identifiable {
    public var id: String
    /// The server's canonical origin.
    public var origin: String
    /// The website data store's identifier: one per company, never shared, removed only after its page is gone.
    public var storeUUID: UUID
    public var name: String
    public var email: String
    public var lastUrl: String?
    /// No one is signed in here (a new company, a sign-out, an expired session).
    public var signedOut: Bool
    /// When it was last on screen, for the warm pool and the Quick Actions (seconds since 1970).
    public var lastShownAt: Double

    public init(id: String, origin: String, storeUUID: UUID, name: String = "", email: String = "", lastUrl: String? = nil,
                signedOut: Bool = true, lastShownAt: Double = 0)
    {
        self.id = id
        self.origin = origin
        self.storeUUID = storeUUID
        self.name = name
        self.email = email
        self.lastUrl = lastUrl
        self.signedOut = signedOut
        self.lastShownAt = lastShownAt
    }
}

/// What a company's page is told about every company (`tico.companies.list`, `onChange`; bridge.d.ts CompanyRef).
public struct CompanyRef: Codable, Equatable, Sendable {
    public let id: String
    public let origin: String
    public let name: String
    public let email: String
    public let active: Bool
    /// This entry is the company of the page that asked.
    public let isSelf: Bool
    public let signedOut: Bool
    public let needs: Int

    enum CodingKeys: String, CodingKey {
        case id, origin, name, email, active, isSelf = "self", signedOut, needs
    }

    public init(id: String, origin: String, name: String, email: String, active: Bool, isSelf: Bool, signedOut: Bool, needs: Int) {
        self.id = id
        self.origin = origin
        self.name = name
        self.email = email
        self.active = active
        self.isSelf = isSelf
        self.signedOut = signedOut
        self.needs = needs
    }
}

public enum Companies {
    static let idPattern = #"^[a-z0-9_]{1,40}$"#
    static let detailLimit = 200
    /// What a company is called until its page says its name. Never its host: a widget or another company's page
    /// would otherwise learn where it lives.
    public static let unnamed = "Company"

    public static func isValidId(_ id: String) -> Bool { id.range(of: idPattern, options: .regularExpression) != nil }

    /// A fresh id from random hex.
    public static func newId(hex: String) -> String {
        "c" + String(hex.lowercased().filter { "0123456789abcdef".contains($0) }.prefix(16))
    }

    public static func randomId() -> String {
        newId(hex: UUID().uuidString.replacingOccurrences(of: "-", with: ""))
    }

    static func text(_ v: Any?) -> String {
        guard let s = v as? String else { return "" }
        return String(s.prefix(detailLimit))
    }

    /// The name shown for a company: its own, else "Company".
    public static func displayName(_ name: String) -> String {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? unnamed : trimmed
    }

    /// The name a company is given outside its own page (another company's page, the widgets, the App Intents): its
    /// display name, else "Company" when that name gives away where it lives or who is signed in there (its host, its
    /// origin or the account's email, in any case).
    public static func exportedName(_ company: Company) -> String {
        let name = displayName(company.name)
        let label = name.lowercased()
        let secrets = [company.origin, Address.hostOf(company.origin), WebURL(company.origin)?.host ?? "", company.email]
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }
            .filter { !$0.isEmpty }
        return secrets.contains(where: label.contains) ? unnamed : name
    }
}

public struct CompanyStoreModel: Codable, Equatable, Sendable {
    public var version: Int = 1
    public var active: String?
    public var companies: [Company]

    public init(active: String? = nil, companies: [Company] = []) {
        self.active = active
        self.companies = companies
    }

    public static let empty = CompanyStoreModel()

    /// Reads companies.json's contents. Entries that are not valid are dropped; a repeated origin or store keeps the first.
    public static func parse(_ data: Data, policy: AddressPolicy = .current) -> CompanyStoreModel {
        guard let json = try? JSONSerialization.jsonObject(with: data) else { return .empty }
        return parse(json: json, policy: policy)
    }

    public static func parse(json: Any, policy: AddressPolicy = .current) -> CompanyStoreModel {
        guard let o = json as? [String: Any], (o["version"] as? Int) == 1, let list = o["companies"] as? [Any] else { return .empty }
        var file = CompanyStoreModel()
        var origins = Set<String>()
        var stores = Set<UUID>()
        for raw in list {
            guard let c = raw as? [String: Any], let id = c["id"] as? String, Companies.isValidId(id),
                  let origin = c["origin"] as? String,
                  Address.check(origin, policy: policy).origin == origin, !origins.contains(origin),
                  let storeText = c["storeUUID"] as? String, let store = UUID(uuidString: storeText), !stores.contains(store),
                  !file.companies.contains(where: { $0.id == id })
            else { continue }
            origins.insert(origin)
            stores.insert(store)
            var company = Company(id: id, origin: origin, storeUUID: store, name: Companies.text(c["name"]), email: Companies.text(c["email"]))
            if let last = c["lastUrl"] as? String, Address.isAppURL(last, origin: origin) { company.lastUrl = last }
            company.signedOut = (c["signedOut"] as? Bool) ?? true
            company.lastShownAt = (c["lastShownAt"] as? Double) ?? 0
            file.companies.append(company)
        }
        let active = o["active"] as? String
        file.active = file.companies.contains(where: { $0.id == active }) ? active : file.companies.first?.id
        return file
    }

    public func encoded() -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .prettyPrinted]
        return (try? encoder.encode(self)) ?? Data()
    }

    public func company(_ id: String?) -> Company? { companies.first { $0.id == id } }

    public func findByOrigin(_ origin: String) -> Company? { companies.first { $0.origin == origin } }

    public var addresses: [CompanyAddress] { companies.map { CompanyAddress(id: $0.id, origin: $0.origin) } }

    /// Adds a server, or finds the company it already is. Either way it becomes the active one.
    public func adding(origin: String, id: String, storeUUID: UUID) throws -> (model: CompanyStoreModel, company: Company, existed: Bool) {
        if let existing = findByOrigin(origin) {
            var next = self
            next.active = existing.id
            return (next, existing, true)
        }
        guard Companies.isValidId(id), !companies.contains(where: { $0.id == id || $0.storeUUID == storeUUID }) else {
            throw CompanyError.badId
        }
        let company = Company(id: id, origin: origin, storeUUID: storeUUID)
        var next = self
        next.active = id
        next.companies.append(company)
        return (next, company, false)
    }

    public func removing(_ id: String) -> CompanyStoreModel {
        var next = self
        next.companies.removeAll { $0.id == id }
        if next.active == id { next.active = next.companies.first?.id }
        return next
    }

    public func activating(_ id: String) -> CompanyStoreModel {
        guard companies.contains(where: { $0.id == id }) else { return self }
        var next = self
        next.active = id
        return next
    }

    func updating(_ id: String, _ change: (inout Company) -> Void) -> CompanyStoreModel {
        var next = self
        if let i = next.companies.firstIndex(where: { $0.id == id }) { change(&next.companies[i]) }
        return next
    }

    /// Today's orgInfo: who is signed in here (`tico.companies.reportSelf`).
    public func reportingSelf(_ id: String, name: String, email: String, signedOut: Bool) -> CompanyStoreModel {
        updating(id) {
            $0.name = String(name.prefix(Companies.detailLimit))
            $0.email = String(email.prefix(Companies.detailLimit))
            $0.signedOut = signedOut
        }
    }

    public func settingSignedOut(_ id: String, _ signedOut: Bool) -> CompanyStoreModel {
        updating(id) { $0.signedOut = signedOut }
    }

    public func settingLastUrl(_ id: String, _ url: String) -> CompanyStoreModel {
        updating(id) { if Address.isAppURL(url, origin: $0.origin) { $0.lastUrl = url } }
    }

    public func markingShown(_ id: String, at time: Double) -> CompanyStoreModel {
        updating(id) { $0.lastShownAt = time }
    }

    /// The companies shown most recently first, for the Quick Actions.
    public func recent(limit: Int) -> [Company] {
        Array(companies.enumerated().sorted { a, b in
            a.element.lastShownAt != b.element.lastShownAt ? a.element.lastShownAt > b.element.lastShownAt : a.offset < b.offset
        }.map(\.element).prefix(limit))
    }

    /// The list a company's page is given. Its own entry in full; the others carry only what the switcher draws (id,
    /// name, on screen, signed out, count), never their origin or the account's email. Another company without a name,
    /// or with one that holds its host, origin or email, is "Company".
    public func companyRefs(for forId: String?, stateOf: (String) -> (signedOut: Bool, needs: Int)) -> [CompanyRef] {
        companies.map { c in
            let isSelf = c.id == forId
            let state = stateOf(c.id)
            return CompanyRef(
                id: c.id,
                origin: isSelf ? c.origin : "",
                name: isSelf ? Companies.displayName(c.name) : Companies.exportedName(c),
                email: isSelf ? c.email : "",
                active: c.id == active,
                isSelf: isSelf,
                signedOut: state.signedOut,
                needs: state.needs
            )
        }
    }
}

public enum CompanyError: Error, Equatable {
    case badId
}

/// companies.ts's name.
public func companyRefs(_ model: CompanyStoreModel, forId: String?, stateOf: (String) -> (signedOut: Bool, needs: Int)) -> [CompanyRef] {
    model.companyRefs(for: forId, stateOf: stateOf)
}
