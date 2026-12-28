import Foundation

// "Is this a Tico server, and what does it offer this app?" (desktop/src/main/health.ts). `/healthz` answers without
// sign-in, asked with no cookies and no automatic redirects. A newer server adds `native_bridge` (the bridge version it
// expects) and `native_sign_in` (its /auth/login takes the app's PKCE sign-in); an older one has neither and runs as
// a plain web page.

public struct ServerCapabilities: Codable, Equatable, Sendable {
    public var nativeBridge: Int
    public var nativeSignIn: Bool
    public var release: String?

    public init(nativeBridge: Int = 0, nativeSignIn: Bool = false, release: String? = nil) {
        self.nativeBridge = nativeBridge
        self.nativeSignIn = nativeSignIn
        self.release = release
    }

    /// The bridge is offered only to a server that asks for it.
    public var bridge: Bool { nativeBridge >= 1 }

    /// A page made under these capabilities is still right under `other`: only what the app offers the page counts,
    /// never the server's release, so a deploy does not unload warm pages.
    public func samePage(as other: ServerCapabilities) -> Bool {
        nativeBridge == other.nativeBridge && nativeSignIn == other.nativeSignIn
    }

    public static let none = ServerCapabilities()
}

public enum HealthResult: Equatable, Sendable {
    case tico(ServerCapabilities)
    /// Cloudflare Access answered with its login: the server is there, sign-in happens in the web view.
    case accessLogin
    case failure(String)
}

public enum Health {
    public static func accessLogin(status: Int, location: String?) -> Bool {
        guard (300 ... 399).contains(status), let location, let url = WebURL(location) else { return false }
        return url.scheme == "https" && url.host.hasSuffix(".cloudflareaccess.com") && url.path.hasPrefix("/cdn-cgi/access/login/")
    }

    public static func classify(origin: String, status: Int, location: String?, body: Data?) -> HealthResult {
        if accessLogin(status: status, location: location) { return .accessLogin }
        if (200 ... 299).contains(status), let body, let json = try? JSONSerialization.jsonObject(with: body) as? [String: Any],
           json["service"] as? String == "tico"
        {
            var caps = ServerCapabilities()
            if let bridge = json["native_bridge"] as? Int, !BridgeArgs.isBool(json["native_bridge"]), bridge >= 0, bridge < 1000 {
                caps.nativeBridge = bridge
            }
            caps.nativeSignIn = BridgeArgs.isBool(json["native_sign_in"]) && json["native_sign_in"] as? Bool == true
            caps.release = (json["release"] as? String).map { String($0.prefix(100)) }
            return .tico(caps)
        }
        return .failure("\(Address.hostOf(origin)) did not answer as a Tico server.")
    }

    /// A server known by another name (TICO_DOMAIN_ALIASES) sends /healthz on to its canonical host. The company is
    /// kept under that canonical origin, so its cookies, its bridge check and its links all use one name. Nil unless
    /// the answer is a redirect to /healthz on another https origin.
    public static func canonicalTarget(origin: String, status: Int, location: String?, policy: AddressPolicy = .current) -> String? {
        guard [301, 302, 303, 307, 308].contains(status), let location, !accessLogin(status: status, location: location) else { return nil }
        let absolute = location.hasPrefix("/") && !location.hasPrefix("//") ? origin + location : location
        guard let url = WebURL(absolute), url.path == "/healthz", url.user.isEmpty, url.password.isEmpty,
              let target = url.origin, target != origin, Address.check(target, policy: policy).origin == target
        else { return nil }
        return target
    }
}

/// When the app asks its servers again: always at launch, and on coming back to the foreground only once `interval`
/// seconds have passed since the last ask, so flicking between apps does not ask every server each time.
public struct HealthRefreshGate: Equatable, Sendable {
    public static let interval: Double = 60

    private var last: Double?

    public init() {}

    /// True when an ask should go now (`force`: the launch); it then counts as the last ask.
    public mutating func allow(at now: Double, force: Bool = false) -> Bool {
        if !force, let last, now - last < Self.interval { return false }
        last = now
        return true
    }
}
