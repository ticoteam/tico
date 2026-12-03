import Foundation

// Server addresses (desktop/src/main/address.ts). A company is an origin: whatever path, query or fragment a pasted
// link has is dropped. HTTPS always; plain HTTP to this device (loopback) only in a debug build, for a local server.

/// Which addresses a build accepts. A release build takes HTTPS only; a debug build also takes plain HTTP on loopback.
public enum AddressPolicy: Sendable, Equatable {
    case release
    case debug

    public var allowsLoopbackHTTP: Bool { self == .debug }

    #if DEBUG
        public static let current: AddressPolicy = .debug
    #else
        public static let current: AddressPolicy = .release
    #endif
}

public enum AddressResult: Equatable, Sendable {
    case ok(origin: String)
    case error(String)

    public var origin: String? {
        if case let .ok(origin) = self { return origin }
        return nil
    }

    public var isOK: Bool { origin != nil }
}

public enum Address {
    /// The app is at the root of a company's server.
    public static let appPath = "/"
    static let cloudDomain = "tico.team"
    static let enterAddress = "Enter a server address, such as https://acme.tico.team."

    public static func isLoopback(_ host: String) -> Bool {
        host == "localhost" || host == "127.0.0.1" || host == "[::1]"
    }

    /// What a person typed or pasted into Add company, or a server handed over by a link.
    public static func check(_ raw: String, policy: AddressPolicy = .current) -> AddressResult {
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.isEmpty || text.count > 2048 { return .error(enterAddress) }
        // A bare name is a Tico Cloud company: "acme" is https://acme.tico.team.
        let withHost = text.range(of: #"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"#, options: [.regularExpression, .caseInsensitive]) != nil
            ? "\(text).\(cloudDomain)" : text
        let hasScheme = withHost.range(of: #"^[a-z][a-z0-9+.-]*://"#, options: [.regularExpression, .caseInsensitive]) != nil
        let withScheme = hasScheme ? withHost : "https://\(withHost)"
        guard let url = WebURL(withScheme) else { return .error(enterAddress) }
        guard url.isHTTP else { return .error("Use an https:// server address.") }
        guard !url.host.isEmpty, let origin = url.origin else { return .error(enterAddress) }
        if !url.user.isEmpty || !url.password.isEmpty { return .error("Use an address without a user name or password.") }
        if url.scheme == "http" {
            if !isLoopback(url.host) { return .error("Use HTTPS. Plain HTTP works only for a server on this device.") }
            if !policy.allowsLoopbackHTTP { return .error("Use an https:// server address.") }
        }
        return .ok(origin: origin)
    }

    /// The app's first page on a company's server.
    public static func appURL(_ origin: String) -> String { origin + appPath }

    public static func originOf(_ raw: String) -> String? { WebURL(raw)?.origin }

    /// A page of the app on this origin: the only kind kept as a company's last place.
    public static func isAppURL(_ raw: String, origin: String) -> Bool { isPageURL(raw, origin: origin) }

    /// A page on `origin` the app may load for someone other than that page itself (another company's link, a tico://
    /// link, a page's own switch): never the server's API or sign-in addresses, where a plain GET can act (sign-out is
    /// `GET /api/v2/logout`). Checked on the decoded path, as the server routes it, with no encoded slash in it.
    public static func isPageURL(_ raw: String, origin: String) -> Bool {
        guard let url = WebURL(raw), url.origin == origin else { return false }
        if url.path.range(of: "%2f|%5c", options: [.regularExpression, .caseInsensitive]) != nil { return false }
        guard let decoded = url.path.removingPercentEncoding else { return false }
        let collapsed = decoded.lowercased().replacingOccurrences(of: "/+", with: "/", options: .regularExpression)
        let path = WebURL.resolveDots(collapsed)
        return path.range(of: #"^/(api|auth)(/|$)"#, options: .regularExpression) == nil
    }

    /// The host and a non-default port of an origin, for messages; the origin itself when it does not parse.
    public static func hostOf(_ origin: String) -> String {
        guard let url = WebURL(origin), !url.host.isEmpty else { return origin }
        return url.hostWithPort
    }
}

/// address.ts's names, for reading the two side by side.
public func checkAddress(_ raw: String, policy: AddressPolicy = .current) -> AddressResult { Address.check(raw, policy: policy) }
public func isPageUrl(_ raw: String, origin: String) -> Bool { Address.isPageURL(raw, origin: origin) }
public func hostOf(_ origin: String) -> String { Address.hostOf(origin) }
