import Foundation

// tico:// links (desktop/src/main/deeplink.ts), plus the iOS launchers' own `tico://open?company=<id>`. Every entry
// point (a link, a widget, a Quick Action, a Shortcut) comes through here, so a link from any website gets the same
// checks as a widget tap.

/// A company as the rules see it: its id and its origin.
public struct CompanyAddress: Equatable, Sendable {
    public let id: String
    public let origin: String

    public init(id: String, origin: String) {
        self.id = id
        self.origin = origin
    }
}

public enum DeepLink: Equatable, Sendable {
    /// Show that company, at `url` when given (always one of its app pages), else where it was.
    case open(companyId: String, url: String?)
    /// An unknown server: the Add company sheet, prefilled, which asks before adding anything.
    case add(server: String)
    /// A company id this app no longer has (a removed company's widget or Shortcut): the switcher, never a ghost page.
    case switcher
    /// Only bring the app forward.
    case focus
}

public enum DeepLinks {
    /// A page a link may open: an app page (never /api/ or /auth/) that is not the desktop's small call window.
    public static func isLaunchablePage(_ raw: String, origin: String) -> Bool {
        guard Address.isPageURL(raw, origin: origin), let url = WebURL(raw) else { return false }
        return !url.queryValues("window").contains("1")
    }

    /// - `tico://open?company=<id>`: a launcher's company; an id that is gone opens the switcher.
    /// - `tico://open?u=<encoded https URL>`: the company whose origin matches, at that URL; an unknown server opens Add
    ///   company prefilled with its origin. Never a local copy's token sign-in link: the iOS app has no loopback bypass.
    /// - `tico://<path>` (the desktop's form): the active company at /<path>, when that is one of its pages.
    /// - `tico://signin` is the sign-in sheet's own callback; arriving any other way it only brings the app forward.
    /// Anything else only brings the app forward; a link that is not tico:// at all is nil.
    public static func parse(
        _ raw: String,
        companies: [CompanyAddress],
        activeId: String?,
        policy: AddressPolicy = .current
    ) -> DeepLink? {
        guard raw.count <= 4096, let link = WebURL(raw), link.scheme == "tico" else { return nil }
        let host = link.host.lowercased()
        if host == "signin" { return .focus }

        if host == "open" {
            if let companyId = link.queryValue("company") {
                guard Companies.isValidId(companyId), companies.contains(where: { $0.id == companyId }) else { return .switcher }
                return .open(companyId: companyId, url: nil)
            }
            guard let u = link.queryValue("u") else { return .focus }
            guard Portal.hasHTTPScheme(u), let origin = Address.check(u, policy: policy).origin else { return .focus }
            guard let company = companies.first(where: { $0.origin == origin }) else { return .add(server: origin) }
            guard let href = WebURL(u)?.href, isLaunchablePage(href, origin: company.origin) else {
                return .open(companyId: company.id, url: nil)
            }
            return .open(companyId: company.id, url: href)
        }

        guard let active = companies.first(where: { $0.id == activeId }) else { return .focus }
        let path = (link.host + link.path).replacingOccurrences(of: #"^/+|/+$"#, with: "", options: .regularExpression)
        if path.isEmpty { return .focus }
        // An encoded slash or a dot segment could step a server that decodes paths onto another one.
        if path.range(of: "%2f|%5c", options: [.regularExpression, .caseInsensitive]) != nil { return .focus }
        let decodedSegments = path.split(separator: "/", omittingEmptySubsequences: false).map { $0.removingPercentEncoding ?? String($0) }
        if decodedSegments.contains(where: { $0 == ".." || $0 == "." }) { return .focus }
        let candidate = active.origin + Address.appPath + path + link.search + link.hash
        // A path can never leave the company (`//evil.example`) or reach its API or sign-in (`tico://api/v2/logout`).
        guard let target = WebURL(candidate), target.origin == active.origin, isLaunchablePage(target.href, origin: active.origin) else {
            return .focus
        }
        return .open(companyId: active.id, url: target.href)
    }

    /// The link a launcher (widget, Quick Action, Shortcut) opens for a company.
    public static func companyLink(_ companyId: String) -> String {
        "tico://open?company=\(companyId)"
    }
}

/// deeplink.ts's name.
public func parseDeepLink(_ raw: String, companies: [CompanyAddress], activeId: String?, policy: AddressPolicy = .current) -> DeepLink? {
    DeepLinks.parse(raw, companies: companies, activeId: activeId, policy: policy)
}
