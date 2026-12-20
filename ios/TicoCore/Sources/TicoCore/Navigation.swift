import Foundation

// Where a top-level navigation in a company's web view goes (desktop/src/main/navigation.ts). Pure: the web view's
// navigation delegate applies the decision.

public struct NavContext: Sendable {
    /// The company's canonical origin.
    public var origin: String
    /// A sign-in chain the company's own sign-in started (in the web view) is under way.
    public var signingIn: Bool
    /// The server signs in through the system sheet (`/healthz` native_sign_in): its /auth/login never loads here.
    public var nativeSignIn: Bool
    /// Every other company in the app.
    public var others: [CompanyAddress]
    /// The company's files origin for user-made pages (setFilesOrigin): iframes only, never top level.
    public var filesOrigin: String?

    public init(origin: String, signingIn: Bool = false, nativeSignIn: Bool = false, others: [CompanyAddress] = [], filesOrigin: String? = nil) {
        self.origin = origin
        self.signingIn = signingIn
        self.nativeSignIn = nativeSignIn
        self.others = others
        self.filesOrigin = filesOrigin
    }
}

public enum NavDecision: Equatable, Sendable {
    case stay
    /// Stays, and starts a sign-in chain inside the web view (a server without native sign-in).
    case signIn
    /// Cancelled: the system sign-in sheet takes over, with this /auth/login address's `prompt` and `next`.
    case nativeSignIn(url: String)
    /// Another company's view comes forward; `url` is where to open it, else where it was.
    case switchTo(companyId: String, url: String?)
    /// Handed to Safari (an https page, in an in-app Safari view) or the system (a mail link).
    case external(url: String)
    /// Google refuses sign-in inside an app's web view: a native card says what to do instead of a raw 403.
    case explainGoogle
    case block
}

public enum Navigation {
    static let accessSuffix = ".cloudflareaccess.com"
    /// The company's own sign-in (backend/oidc.py LOGIN_PATH): exactly this path, nothing that merely ends in it.
    public static let loginPath = "/auth/login"

    /// What the system may be handed: https links and mail links, nothing else.
    static func externalOrBlock(_ url: WebURL) -> NavDecision {
        url.scheme == "https" || url.scheme == "mailto" ? .external(url: url.href) : .block
    }

    /// Another company: its view comes forward, at the link only when that is one of its app pages.
    static func switchTo(_ other: CompanyAddress, _ url: WebURL) -> NavDecision {
        DeepLinks.isLaunchablePage(url.href, origin: other.origin)
            ? .switchTo(companyId: other.id, url: url.href) : .switchTo(companyId: other.id, url: nil)
    }

    /// Cloudflare Access's login for this company's host: /cdn-cgi/access/login/<host> on <team>.cloudflareaccess.com.
    static func accessLogin(_ url: WebURL, host: String) -> Bool {
        guard url.scheme == "https", url.host.hasSuffix(accessSuffix) else { return false }
        let prefix = "/cdn-cgi/access/login/"
        guard url.path.hasPrefix(prefix) else { return false }
        return url.path.dropFirst(prefix.count).split(separator: "/", omittingEmptySubsequences: false).first.map(String.init) == host
    }

    public static func decide(_ raw: String, _ ctx: NavContext) -> NavDecision {
        guard let url = WebURL(raw) else { return .block }
        if url.href == "about:blank" { return .stay }
        if !url.isHTTP { return externalOrBlock(url) }

        if url.origin == ctx.origin {
            guard url.path == loginPath else { return .stay }
            return ctx.nativeSignIn ? .nativeSignIn(url: url.href) : .signIn
        }
        // Isolation comes before any sign-in exception: another company always opens in its own view (its own
        // store), and the files origin never loads top level, in the middle of a sign-in chain too.
        if let other = ctx.others.first(where: { $0.origin == url.origin }) { return switchTo(other, url) }
        if let files = ctx.filesOrigin, url.origin == files { return .block }
        if accessLogin(url, host: WebURL(ctx.origin)?.hostWithPort ?? "") { return .signIn }
        // Before the chain's own rule: Google answers an embedded web view with 403 disallowed_useragent.
        if url.host == "accounts.google.com" && url.scheme == "https" && !ctx.nativeSignIn { return .explainGoogle }
        let secure = url.scheme == "https" || Address.isLoopback(url.host)
        if ctx.signingIn && secure { return .stay }
        return externalOrBlock(url)
    }

    /// A new-window request (`window.open`, `target=_blank`). No page gets a second window: the company's own address
    /// opens in its own view, the one with its cookie (Safari's would have none and get a 401), as a top-level
    /// navigation would; another company switches; anything else Safari may open goes there (a files-origin page's
    /// "Open in new tab" too), and the rest is dropped.
    public static func decideNewWindow(_ raw: String, _ ctx: NavContext) -> NavDecision {
        guard let url = WebURL(raw) else { return .block }
        if url.isHTTP, url.origin == ctx.origin { return decide(raw, ctx) }
        if let other = ctx.others.first(where: { $0.origin == url.origin }) { return switchTo(other, url) }
        return externalOrBlock(url)
    }

    /// A main-frame answer the web view cannot show, or one the server sends as a file (`Content-Disposition:
    /// attachment`), is downloaded and handed to the share sheet: shown inline it would fail, or leave the person on a
    /// raw file with no way back.
    public static func isDownload(canShowMIMEType: Bool, contentDisposition: String?) -> Bool {
        guard canShowMIMEType else { return true }
        let kind = contentDisposition?.split(separator: ";", maxSplits: 1).first?.trimmingCharacters(in: .whitespaces).lowercased()
        return kind == "attachment"
    }

    /// A link the page marks as a download (`<a download>`): its own origin's files, and what the page made itself
    /// (blob: of its own origin, data:). Anything else goes through the navigation rules.
    public static func downloadAllowed(_ raw: String, origin: String) -> Bool {
        if raw.hasPrefix("data:") { return true }
        if raw.hasPrefix("blob:") { return WebURL(String(raw.dropFirst(5)))?.origin == origin }
        guard let url = WebURL(raw), url.isHTTP else { return false }
        return url.origin == origin
    }

    /// A file name for a download, from what the server or page suggested: one path component, no control characters,
    /// never hidden or empty.
    public static func downloadFileName(_ suggested: String) -> String {
        let bad = CharacterSet(charactersIn: "/\\:").union(.controlCharacters)
        var name = String(String.UnicodeScalarView(suggested.unicodeScalars.filter { !bad.contains($0) }))
        name = name.trimmingCharacters(in: .whitespaces)
        while name.hasPrefix(".") { name.removeFirst() }
        if name.count > 120 {
            let ext = (name as NSString).pathExtension
            let keep = ext.isEmpty || ext.count > 10 ? "" : "." + ext
            name = String(name.prefix(120 - keep.count)) + keep
        }
        return name.isEmpty ? "download" : name
    }

    /// A navigation inside an iframe. The page's own frames (a user-made page on the files origin, the server's
    /// /visuals/ redirect to it) load as a browser would; only schemes no frame needs are refused.
    public static func subframeAllowed(_ raw: String) -> Bool {
        guard let url = WebURL(raw) else { return false }
        return ["https", "http", "about", "blob", "data"].contains(url.scheme)
    }

    /// A top-level page committed: back on the company origin, a sign-in chain is over.
    public static func signInOver(_ committedURL: String, origin: String) -> Bool {
        WebURL(committedURL)?.origin == origin
    }

    /// A top-level navigation the company's own page starts that is not itself a sign-in: a chain an earlier
    /// /auth/login started but never committed is over.
    public static func leftSignIn(from fromURL: String, to toURL: String, origin: String) -> Bool {
        guard let from = WebURL(fromURL), from.origin == origin, from.path != loginPath else { return false }
        return decide(toURL, NavContext(origin: origin)) != .signIn
    }

    /// WebKit still prompts. A bridged page may ask for Live audio only, never camera or combined capture.
    public static func mediaCaptureAllowed(requestingOrigin: String?, isMainFrame: Bool, companyOrigin: String,
                                           nativeCalls: Bool, microphoneOnly: Bool, activePage: Bool, callBusy: Bool) -> Bool {
        activePage && !callBusy && isMainFrame && requestingOrigin == companyOrigin && (!nativeCalls || microphoneOnly)
    }
}

/// navigation.ts's names.
public func decideNavigation(_ raw: String, _ ctx: NavContext) -> NavDecision { Navigation.decide(raw, ctx) }
public func decideNewWindow(_ raw: String, _ ctx: NavContext) -> NavDecision { Navigation.decideNewWindow(raw, ctx) }

/// The files origin a page names with `setFilesOrigin`: a bare https origin (http on loopback in a debug build) on a
/// different host from the company's own. The same host on another port is refused, since cookies are per host.
public func filesOrigin(_ raw: String, companyOrigin: String, policy: AddressPolicy = .current) -> String? {
    guard raw.count <= 2048, let url = WebURL(raw), let origin = url.origin else { return nil }
    let secure = url.scheme == "https" || (url.scheme == "http" && Address.isLoopback(url.host) && policy.allowsLoopbackHTTP)
    let bare = raw.hasSuffix("/") ? String(raw.dropLast()) : raw
    guard secure, url.user.isEmpty, url.password.isEmpty, origin == bare.lowercased() || origin == bare else { return nil }
    guard let company = WebURL(companyOrigin), company.host != url.host else { return nil }
    return origin
}
