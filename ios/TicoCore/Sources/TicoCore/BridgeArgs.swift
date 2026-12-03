import Foundation

// Checks for everything a page sends the app over `window.tico` (desktop/src/main/validate.ts). Every handler runs
// these first and refuses anything else. Pure.

public struct BadArgument: Error, Equatable, CustomStringConvertible {
    public let what: String
    public init(_ what: String) { self.what = what }
    public var description: String { "Refused: \(what)" }
}

public struct SelfInfo: Equatable, Sendable {
    public let name: String
    public let email: String
    public let signedOut: Bool

    public init(name: String, email: String, signedOut: Bool) {
        self.name = name
        self.email = email
        self.signedOut = signedOut
    }
}

/// What `tico.calls.join` carries: the page fetched the join token with its own cookie and hands it over.
public struct CallJoin: Equatable, Sendable {
    public let callId: String
    public let url: String
    public let token: String
    public let title: String
    public let muted: Bool

    public init(callId: String, url: String, token: String, title: String, muted: Bool) {
        self.callId = callId
        self.url = url
        self.token = token
        self.title = title
        self.muted = muted
    }
}

/// The three places a page may ask for a tap of the phone.
public enum HapticKind: String, Sendable, CaseIterable {
    case send, mute, `switch`
}

public enum BridgeArgs {
    public static func companyId(_ v: Any?) throws -> String {
        guard let s = v as? String, Companies.isValidId(s) else { throw BadArgument("company id") }
        return s
    }

    /// Call ids are the server's UUIDs.
    public static func callId(_ v: Any?) throws -> String {
        guard let s = v as? String, s.range(of: #"^[A-Za-z0-9_-]{1,64}$"#, options: .regularExpression) != nil else { throw BadArgument("call id") }
        return s
    }

    public static func count(_ v: Any?) throws -> Int {
        guard let n = v as? NSNumber, !isBool(v), let i = Int(exactly: n.doubleValue), (0 ... 99999).contains(i) else { throw BadArgument("count") }
        return i
    }

    public static func bool(_ v: Any?) throws -> Bool {
        guard isBool(v), let b = v as? Bool else { throw BadArgument("flag") }
        return b
    }

    /// A URL that must be on `origin`.
    public static func urlOnOrigin(_ v: Any?, origin: String) throws -> String {
        guard let s = v as? String, s.count <= 4096, let url = WebURL(s) else { throw BadArgument("url") }
        guard url.origin == origin else { throw BadArgument("url on another origin") }
        return url.href
    }

    /// The page `companies.switchTo` may load: only for the calling company itself, and only an app page. Switching to
    /// another company ignores it, so no company can drive another's session.
    public static func switchURL(_ v: Any?, callerId: String, targetId: String, origin: String) throws -> String? {
        if v == nil || v is NSNull || callerId != targetId { return nil }
        let url = try urlOnOrigin(v, origin: origin)
        guard DeepLinks.isLaunchablePage(url, origin: origin) else { throw BadArgument("url is not a page of the app") }
        return url
    }

    /// A server address to prefill Add company with: only a valid one is used, anything else is ignored.
    public static func serverPrefill(_ v: Any?, policy: AddressPolicy = .current) throws -> String? {
        if v == nil || v is NSNull { return nil }
        guard let s = v as? String, s.count <= 2048 else { throw BadArgument("server") }
        return Address.check(s, policy: policy).origin
    }

    public static func selfInfo(_ v: Any?) throws -> SelfInfo {
        guard let o = v as? [String: Any], Set(o.keys).isSubset(of: ["name", "email", "signedOut"]),
              let name = o["name"] as? String, let email = o["email"] as? String, isBool(o["signedOut"]),
              let signedOut = o["signedOut"] as? Bool, name.count <= 200, email.count <= 200
        else { throw BadArgument("self info") }
        return SelfInfo(name: name, email: email, signedOut: signedOut)
    }

    public static func filesOrigin(_ v: Any?, companyOrigin: String, policy: AddressPolicy = .current) throws -> String {
        guard let s = v as? String, let origin = TicoCore.filesOrigin(s, companyOrigin: companyOrigin, policy: policy) else {
            throw BadArgument("files origin")
        }
        return origin
    }

    public static func haptic(_ v: Any?) throws -> HapticKind {
        guard let s = v as? String, let kind = HapticKind(rawValue: s) else { throw BadArgument("haptic") }
        return kind
    }

    public static func callJoin(_ v: Any?) throws -> CallJoin {
        guard let o = v as? [String: Any], Set(o.keys).isSubset(of: ["callId", "url", "token", "title", "muted"]) else { throw BadArgument("call") }
        let id = try callId(o["callId"])
        guard let url = o["url"] as? String, url.count <= 2048, let parsed = WebURL(url), ["wss", "https"].contains(parsed.scheme),
              !parsed.host.isEmpty, parsed.user.isEmpty
        else { throw BadArgument("call url") }
        guard let token = o["token"] as? String, !token.isEmpty, token.count <= 8192,
              token.range(of: #"^[A-Za-z0-9._-]+$"#, options: .regularExpression) != nil
        else { throw BadArgument("call token") }
        let title = (o["title"] as? String).map { String($0.prefix(200)) } ?? ""
        let muted = o["muted"] == nil ? false : try bool(o["muted"])
        return CallJoin(callId: id, url: url, token: token, title: title, muted: muted)
    }

    /// Only the main frame, while it is on the company's canonical origin, may call the app. `port` is WebKit's
    /// (0 for the scheme's default).
    public static func senderAllowed(scheme: String?, host: String?, port: Int, isMainFrame: Bool, origin: String) -> Bool {
        guard isMainFrame, let scheme, let host, !host.isEmpty, let own = WebURL(origin) else { return false }
        let lowerScheme = scheme.lowercased()
        let defaultPort = lowerScheme == "https" ? 443 : lowerScheme == "http" ? 80 : -1
        let senderPort: Int? = port == 0 || port == defaultPort ? nil : port
        let senderHost = host.contains(":") && !host.hasPrefix("[") ? "[\(host)]" : host
        return lowerScheme == own.scheme && senderHost.lowercased() == own.host && senderPort == own.port
    }

    /// A view's top-level page is its company's own (not a provider's sign-in page, nor anything else it reached).
    public static func onOwnOrigin(_ pageURL: String?, origin: String) -> Bool {
        guard let pageURL, let url = WebURL(pageURL) else { return false }
        return url.origin == origin
    }

    static func isBool(_ v: Any?) -> Bool {
        guard let n = v as? NSNumber else { return v is Bool }
        return CFGetTypeID(n) == CFBooleanGetTypeID()
    }
}
