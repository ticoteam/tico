import CryptoKit
import Foundation

// Native sign-in. Google refuses sign-in inside an app's web view, and a cookie set in the system sign-in sheet never
// reaches a WKWebView, so the server's PKCE one-time code is the bridge: the sheet runs /auth/login and comes back to
// `tico://signin#tico_code=…`; the company's own web view then POSTs the code and the verifier to /auth/session, and
// the server sets the session cookie in that view's store. The verifier never leaves the app's memory.

public enum PKCE {
    /// 32 random bytes, base64url: a 43-character verifier (RFC 7636).
    public static func verifier() -> String {
        var bytes = [UInt8](repeating: 0, count: 32)
        for i in bytes.indices { bytes[i] = UInt8.random(in: 0 ... 255) }
        return base64url(Data(bytes))
    }

    public static func challenge(for verifier: String) -> String {
        base64url(Data(SHA256.hash(data: Data(verifier.utf8))))
    }

    static func base64url(_ data: Data) -> String {
        data.base64EncodedString().replacingOccurrences(of: "+", with: "-").replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }
}

public enum SignInErrorKind: String, Equatable, Sendable {
    /// The provider could not be reached.
    case unavailable
    /// The account is not on this company's list.
    case notOnRoster = "not_on_roster"
    /// Anything else, a wait for the server or the page that ran out included.
    case failed
}

public enum SignInCallback: Equatable, Sendable {
    case code(String)
    case error(SignInErrorKind, email: String? = nil)
    /// Not the sign-in callback at all.
    case invalid
}

public enum NativeSignIn {
    public static let callbackScheme = "tico"
    public static let callback = "tico://signin"
    public static let sessionPath = "/auth/session"
    /// The server's sign-out (backend/auth.py LOGOUT_PATH): it deletes the session and its cookie, then redirects.
    public static let logoutPath = "/api/v2/logout"
    /// The header that marks the POST as the app's own: a form on another site cannot add it.
    public static let header = "Tico-Native-Sign-In"
    /// From the moment the signed-in page loaded until it reports who is signed in: a slow phone network may take
    /// most of it to load the page's scripts and ask /api/v2/me.
    public static let verifyTimeout: TimeInterval = 35
    /// From the code coming back until the POST to /auth/session has loaded: a POST that never answers still ends.
    public static let finishTimeout: TimeInterval = 45

    /// The prompts the server forwards to the provider.
    static let prompts: Set<String> = ["select_account", "login", "consent", "none"]

    /// `<origin>/auth/login?next=tico://signin&code_challenge=…&code_challenge_method=S256[&prompt=…]`.
    public static func loginURL(origin: String, challenge: String, prompt: String? = nil) -> String {
        var parts = URLComponents()
        parts.queryItems = [
            URLQueryItem(name: "next", value: callback),
            URLQueryItem(name: "code_challenge", value: challenge),
            URLQueryItem(name: "code_challenge_method", value: "S256"),
        ] + (prompt.flatMap { prompts.contains($0) ? [URLQueryItem(name: "prompt", value: $0)] : nil } ?? [])
        let query = parts.percentEncodedQuery?.replacingOccurrences(of: ":", with: "%3A").replacingOccurrences(of: "/", with: "%2F") ?? ""
        return origin + Navigation.loginPath + "?" + query
    }

    /// The `prompt` an intercepted /auth/login carried, when it is one the server forwards. Also honors `fresh=1`
    /// (sent by /auth/signed-out's "Sign in again") as `select_account`, matching backend/oidc.py.
    public static func prompt(fromLoginURL raw: String) -> String? {
        guard let url = WebURL(raw) else { return nil }
        if let value = url.queryValue("prompt"), prompts.contains(value) { return value }
        if let fresh = url.queryValue("fresh"), !fresh.isEmpty, fresh != "0" { return "select_account" }
        return nil
    }

    /// The page an intercepted /auth/login was for (`next`), when the server would go there after sign-in: a path on
    /// the company's own origin, as backend/oidc.py safe_next allows it (never another origin, a protocol-relative
    /// address, a backslash, a space or a control character, nor /auth/ itself).
    public static func next(fromLoginURL raw: String) -> String? {
        guard let value = WebURL(raw)?.queryValue("next") else { return nil }
        return safeNext(value)
    }

    public static func safeNext(_ value: String) -> String? {
        guard value.count <= 2048, value.range(of: #"^/[^/\\\s][^\s\\]*$"#, options: .regularExpression) != nil,
              !value.hasPrefix("/auth/"), !value.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 })
        else { return nil }
        return value
    }

    /// Reads what the sign-in sheet came back with: exactly `tico://signin`, with the code or the error in the fragment.
    public static func parseCallback(_ raw: String) -> SignInCallback {
        guard let url = WebURL(raw), url.scheme == callbackScheme, url.host.lowercased() == "signin",
              url.path.isEmpty || url.path == "/", let fragment = url.fragment
        else { return .invalid }
        let fields = WebURL("x:?\(fragment)")
        if let code = fields?.queryValue("tico_code"), code.range(of: #"^[A-Za-z0-9._~-]{8,512}$"#, options: .regularExpression) != nil {
            return .code(code)
        }
        if let error = fields?.queryValue("error") {
            let rawEmail = fields?.queryValue("email")?.trimmingCharacters(in: .whitespacesAndNewlines)
            let email = (rawEmail?.isEmpty == false) ? rawEmail : nil
            return .error(SignInErrorKind(rawValue: error) ?? .failed, email: email)
        }
        return .invalid
    }

    /// The form the company's web view POSTs to /auth/session; the server then goes to `next`.
    public static func sessionBody(code: String, verifier: String, next: String? = nil) -> Data {
        var body = "code=\(formEncode(code))&code_verifier=\(formEncode(verifier))"
        if let next = next.flatMap(safeNext) { body += "&next=\(formEncode(next))" }
        return Data(body.utf8)
    }

    /// The POST /auth/session request the company's web view loads. Sets Origin explicitly because
    /// WKWebView.load(URLRequest) otherwise sends `Origin: null`, which backend/oidc.py refuses.
    public static func sessionRequest(origin: String, code: String, verifier: String, next: String? = nil) -> URLRequest? {
        guard let url = URL(string: origin + sessionPath) else { return nil }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/x-www-form-urlencoded", forHTTPHeaderField: "Content-Type")
        request.setValue("1", forHTTPHeaderField: header)
        request.setValue(origin, forHTTPHeaderField: "Origin")
        request.httpBody = sessionBody(code: code, verifier: verifier, next: next)
        return request
    }

    /// Whether the revoking view follows a step of the sign-out: the sign-out itself, and an identity proxy's own
    /// sign-out on the company's origin. Anything after it (the signed-out page, a sign-in it would start) is not
    /// loaded: the session is gone once the sign-out answered.
    public static func revokeFollows(_ raw: String, origin: String) -> Bool {
        guard let url = WebURL(raw), url.origin == origin else { return false }
        return url.path == logoutPath || url.path == "/cdn-cgi/access/logout"
    }

    /// application/x-www-form-urlencoded: everything but unreserved characters escaped, so a `+` stays a plus.
    static func formEncode(_ s: String) -> String {
        var unreserved = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
        unreserved.insert(charactersIn: "-._~")
        return s.addingPercentEncoding(withAllowedCharacters: unreserved) ?? ""
    }
}

/// One sign-in at a time, tied to its company and its attempt (`authGen`). A company counts as signed in only when its
/// own page reports a signed-in person. The POST has `finishTimeout` to load, then the page `verifyTimeout` to report;
/// either running out is a failure, and the half-made session is revoked. Checked as TicoIosSignIn.tla:
/// NoFalseSignedIn, NoStuckSheet, CleanSignedOut, SingleRedeem.
public struct SignInFlow: Equatable, Sendable {
    public enum Phase: Equatable, Sendable {
        case idle
        /// The system sheet is up.
        case sheet
        /// The code is back; the web view is posting it.
        case finishing
        /// The cookie is set; waiting for the page to report who is signed in.
        case checking
        case signedIn
        case failed(SignInErrorKind)
    }

    public enum Event: Equatable, Sendable {
        /// `next`: the page the intercepted /auth/login was for, where the server goes once signed in.
        case start(companyId: String, prompt: String?, next: String? = nil)
        case sheetCancelled(authGen: Int)
        case callback(SignInCallback, authGen: Int)
        case sessionLoaded(authGen: Int)
        case sessionFailed(authGen: Int)
        case reportSelf(companyId: String, signedOut: Bool)
        case timeout(authGen: Int)
        case cancelCompany(String)
        case dismissError
    }

    public enum Effect: Equatable, Sendable {
        case openSheet(companyId: String, challenge: String, prompt: String?, authGen: Int)
        case closeSheet
        case postSession(companyId: String, code: String, verifier: String, next: String?, authGen: Int)
        /// Replaces any timer running: `timeout(authGen:)` once `seconds` pass.
        case startTimer(authGen: Int, seconds: TimeInterval)
        /// GET /api/v2/logout in that company's website data store (its page loaded or not): a session the page never
        /// confirmed does not linger.
        case revoke(companyId: String)
        case showError(companyId: String, SignInErrorKind, email: String? = nil)
        case signedIn(companyId: String)
    }

    public private(set) var phase: Phase = .idle
    public private(set) var companyId: String?
    public private(set) var authGen = 0
    var verifier: String?
    var next: String?
    var redeemed = false

    public init() {}

    public var inFlight: Bool {
        switch phase {
        case .sheet, .finishing, .checking: true
        default: false
        }
    }

    public mutating func handle(_ event: Event, newVerifier: () -> String = PKCE.verifier) -> [Effect] {
        switch event {
        case let .start(id, prompt, next):
            // One sheet at a time: a second start while one is up is ignored.
            guard !inFlight else { return [] }
            authGen += 1
            companyId = id
            let v = newVerifier()
            verifier = v
            self.next = next.flatMap(NativeSignIn.safeNext)
            redeemed = false
            phase = .sheet
            return [.openSheet(companyId: id, challenge: PKCE.challenge(for: v), prompt: prompt, authGen: authGen)]

        case let .sheetCancelled(gen):
            guard gen == authGen, phase == .sheet else { return [] }
            reset(to: .idle)
            return []

        case let .callback(result, gen):
            guard gen == authGen, phase == .sheet, let id = companyId else { return [] }
            switch result {
            case let .code(code):
                guard let v = verifier, !redeemed else { return [] }
                redeemed = true
                phase = .finishing
                return [.postSession(companyId: id, code: code, verifier: v, next: next, authGen: gen),
                        .startTimer(authGen: gen, seconds: NativeSignIn.finishTimeout)]
            case let .error(kind, email):
                reset(to: .failed(kind))
                return [.showError(companyId: id, kind, email: email)]
            case .invalid:
                reset(to: .failed(.failed))
                return [.showError(companyId: id, .failed, email: nil)]
            }

        case let .sessionLoaded(gen):
            guard gen == authGen, phase == .finishing else { return [] }
            phase = .checking
            // The page's wait starts once it loaded, not while the POST was still on its way.
            return [.startTimer(authGen: gen, seconds: NativeSignIn.verifyTimeout)]

        case let .sessionFailed(gen):
            guard gen == authGen, phase == .finishing, let id = companyId else { return [] }
            reset(to: .failed(.failed))
            return [.revoke(companyId: id), .showError(companyId: id, .failed, email: nil)]

        case let .reportSelf(id, signedOut):
            guard id == companyId, phase == .finishing || phase == .checking, !signedOut else { return [] }
            reset(to: .signedIn)
            return [.signedIn(companyId: id)]

        case let .timeout(gen):
            guard gen == authGen, phase == .finishing || phase == .checking, let id = companyId else { return [] }
            reset(to: .failed(.failed))
            return [.revoke(companyId: id), .showError(companyId: id, .failed, email: nil)]

        case let .cancelCompany(id):
            guard companyId == id else { return [] }
            let close: [Effect] = phase == .sheet ? [.closeSheet] : []
            reset(to: .idle)
            return close

        case .dismissError:
            if case .failed = phase { phase = .idle }
            return []
        }
    }

    private mutating func reset(to phase: Phase) {
        self.phase = phase
        verifier = nil
        next = nil
    }
}
