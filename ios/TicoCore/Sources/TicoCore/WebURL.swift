import Foundation

/// The parts of a URL the shell's rules read, normalised the way a browser's URL parser (WHATWG) does for them:
/// a lower-case scheme and host, the default port dropped from the origin, and dot segments resolved in an http(s)
/// path. Foundation's parser is stricter than a browser's; anything it refuses is refused here too, which only ever
/// turns a link away.
public struct WebURL: Equatable, Sendable {
    public let scheme: String
    public let hasAuthority: Bool
    public let user: String
    public let password: String
    /// Lower case for http(s); IPv6 keeps its brackets (`[::1]`), as a browser's `hostname` does.
    public let host: String
    /// Nil when absent or the scheme's default.
    public let port: Int?
    /// Percent-encoded, as given; for http(s), with dot segments resolved and never empty.
    public let path: String
    /// Without the `?`; nil when there is none.
    public let query: String?
    /// Without the `#`; nil when there is none.
    public let fragment: String?

    public init?(_ raw: String) {
        guard let url = URL(string: raw, encodingInvalidCharacters: false),
              let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              let rawScheme = parts.scheme, !rawScheme.isEmpty
        else { return nil }
        let scheme = rawScheme.lowercased()
        let special = scheme == "http" || scheme == "https"
        self.scheme = scheme
        let authority = raw.dropFirst(rawScheme.count + 1).hasPrefix("//")
        hasAuthority = authority
        user = parts.percentEncodedUser ?? ""
        password = parts.percentEncodedPassword ?? ""
        let host = parts.percentEncodedHost ?? ""
        if special {
            // A browser decodes and validates the host; a percent sign or a space left in one is not a server name.
            // An http(s) URL has a host. Foundation reads `https:x` as a path with none; a browser would read x as the
            // host, so refusing it only turns a link away.
            if host.isEmpty || host.contains("%") || host.contains(" ") { return nil }
            self.host = host.lowercased()
        } else {
            self.host = host
        }
        let defaultPort = scheme == "https" ? 443 : scheme == "http" ? 80 : nil
        port = parts.port.flatMap { $0 == defaultPort ? nil : $0 }
        let rawPath = parts.percentEncodedPath
        path = special ? WebURL.resolveDots(rawPath.isEmpty ? "/" : rawPath) : rawPath
        query = parts.percentEncodedQuery
        fragment = parts.percentEncodedFragment
    }

    public var isHTTP: Bool { scheme == "http" || scheme == "https" }

    /// `scheme://host[:port]` for an http(s) URL with a host; nil otherwise (a browser's opaque origin, "null").
    public var origin: String? {
        guard isHTTP, !host.isEmpty else { return nil }
        return "\(scheme)://\(host)\(port.map { ":\($0)" } ?? "")"
    }

    /// The host and a non-default port, as a browser's `host`.
    public var hostWithPort: String { host + (port.map { ":\($0)" } ?? "") }

    /// The whole URL again, normalised.
    public var href: String {
        var out = scheme + ":"
        if hasAuthority {
            out += "//"
            if !user.isEmpty || !password.isEmpty {
                out += user + (password.isEmpty ? "" : ":" + password) + "@"
            }
            out += hostWithPort
        }
        out += path
        if let query { out += "?" + query }
        if let fragment { out += "#" + fragment }
        return out
    }

    /// A browser's `search`: empty when there is no query or only a `?`.
    public var search: String { (query?.isEmpty ?? true) ? "" : "?" + query! }
    /// A browser's `hash`: empty when there is no fragment or only a `#`.
    public var hash: String { (fragment?.isEmpty ?? true) ? "" : "#" + fragment! }

    /// Every value of `name` in the query, decoded as a form (`URLSearchParams.getAll`).
    public func queryValues(_ name: String) -> [String] {
        guard let query, !query.isEmpty else { return [] }
        var out: [String] = []
        for pair in query.split(separator: "&", omittingEmptySubsequences: true) {
            let parts = pair.split(separator: "=", maxSplits: 1, omittingEmptySubsequences: false)
            let key = WebURL.formDecode(String(parts[0]))
            if key == name { out.append(WebURL.formDecode(parts.count > 1 ? String(parts[1]) : "")) }
        }
        return out
    }

    /// The first value of `name` in the query (`URLSearchParams.get`).
    public func queryValue(_ name: String) -> String? { queryValues(name).first }

    static func formDecode(_ s: String) -> String {
        let spaced = s.replacingOccurrences(of: "+", with: " ")
        return spaced.removingPercentEncoding ?? spaced
    }

    /// RFC 3986 remove_dot_segments, with a browser's `%2e` spelling of a dot counted as one.
    static func resolveDots(_ path: String) -> String {
        func kind(_ segment: Substring) -> Int {
            let s = segment.lowercased()
            if s == "." || s == "%2e" { return 1 }
            if s == ".." || s == ".%2e" || s == "%2e." || s == "%2e%2e" { return 2 }
            return 0
        }
        let segments = path.split(separator: "/", omittingEmptySubsequences: false).dropFirst()
        var out: [Substring] = []
        var trailingSlash = false
        for segment in segments {
            switch kind(segment) {
            case 1:
                trailingSlash = true
            case 2:
                if !out.isEmpty { out.removeLast() }
                trailingSlash = true
            default:
                out.append(segment)
                trailingSlash = false
            }
        }
        return "/" + out.joined(separator: "/") + (trailingSlash && !out.isEmpty ? "/" : "")
    }
}
