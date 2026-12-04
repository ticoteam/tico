import Foundation

// "Sign in to Tico" through the Tico Cloud portal (desktop/src/main/portal.ts). The portal lists the person's Cloud
// companies; when they pick, it goes to `{portal}/desktop/orgs/done?issuer=<origin>&org=<server>...`. On iOS that
// address ends the system sign-in sheet (an `.https` callback on app.tico.dev) and is read here.

public struct Picks: Equatable, Sendable {
    public let issuer: String
    public let servers: [String]

    public init(issuer: String, servers: [String]) {
        self.issuer = issuer
        self.servers = servers
    }
}

public enum Portal {
    public static let defaultPortal = "https://app.tico.dev"
    public static let donePath = "/desktop/orgs/done"

    /// TICO_PORTAL_URL (tests, development) when it is a valid address, else Tico Cloud's portal.
    public static func origin(env: String?, policy: AddressPolicy = .current) -> String {
        if let env, let origin = Address.check(env, policy: policy).origin { return origin }
        return defaultPortal
    }

    public static func page(_ portal: String) -> String { "\(portal)/desktop/orgs" }

    /// Starts the Cloud picker through the portal's account chooser so a second or third Tico Cloud account can be
    /// picked without reusing an existing portal session cookie.
    public static func switchAccountPage(_ portal: String) -> String {
        "\(portal)/auth/login?next=%2Fdesktop%2Forgs&prompt=select_account"
    }

    public static func isDone(_ portal: String, _ raw: String) -> Bool {
        guard let url = WebURL(raw) else { return false }
        return url.origin == portal && url.path == donePath
    }

    /// A done page is the portal's own answer only when the portal's page asked for it: the frame that started the
    /// navigation is on the portal's origin, and so is the page it leaves.
    public static func doneFromPortal(_ portal: String, _ raw: String, initiatorOrigin: String?, from: String?) -> Bool {
        guard isDone(portal, raw), initiatorOrigin == portal, let from else { return false }
        return WebURL(from)?.origin == portal
    }

    /// The picks a done page carries: exactly one issuer (an origin, never Google's or the portal's own host), and each
    /// server valid as a typed address, repeats dropped. Nil without a usable issuer.
    public static func parsePicks(_ portal: String, _ raw: String, policy: AddressPolicy = .current) -> Picks? {
        guard isDone(portal, raw), let url = WebURL(raw) else { return nil }
        let issuers = url.queryValues("issuer")
        guard issuers.count == 1 else { return nil }
        let issuerRaw = issuers[0]
        guard hasHTTPScheme(issuerRaw), let issuer = Address.check(issuerRaw, policy: policy).origin,
              let issuerURL = WebURL(issuerRaw)
        else { return nil }
        if issuerURL.path != "/" || !issuerURL.search.isEmpty || !issuerURL.hash.isEmpty { return nil }
        guard let host = WebURL(issuer)?.host, let portalHost = WebURL(portal)?.host else { return nil }
        if host == "google.com" || host.hasSuffix(".google.com") || (!Address.isLoopback(host) && host == portalHost) {
            return nil
        }
        var servers: [String] = []
        for org in url.queryValues("org") where hasHTTPScheme(org) {
            if let origin = Address.check(org, policy: policy).origin, !servers.contains(origin) { servers.append(origin) }
        }
        return Picks(issuer: issuer, servers: servers)
    }

    static func hasHTTPScheme(_ raw: String) -> Bool {
        raw.range(of: #"^https?://"#, options: [.regularExpression, .caseInsensitive]) != nil
    }
}

/// portal.ts's name.
public func parsePicks(_ portal: String, _ raw: String, policy: AddressPolicy = .current) -> Picks? {
    Portal.parsePicks(portal, raw, policy: policy)
}
