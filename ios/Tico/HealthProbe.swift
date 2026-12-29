import Foundation
import Observation
import os
import TicoCore

/// Asks a server's `/healthz` what it offers this app (`native_bridge`, `native_sign_in`), on the canonical app host,
/// never a files origin. With no cookies and no automatic redirects, as the desktop asks: a redirect is read, not
/// followed, so a domain alias resolves to its canonical origin and Cloudflare Access's login counts as "there".
/// Answers are kept per company and asked again when the app comes to the foreground.
@MainActor
@Observable
final class HealthProbe {
    struct Probe: Equatable {
        let origin: String
        let result: HealthResult
    }

    private(set) var capabilities: [String: ServerCapabilities]
    @ObservationIgnored private let defaultsKey = "tico.health.v1"
    @ObservationIgnored private let session: URLSession
    /// Bumped per company by each refresh and by `forget`: an answer that comes back after a newer one was asked is dropped.
    @ObservationIgnored private var generations: [String: Int] = [:]
    @ObservationIgnored private let log = Logger(subsystem: "team.tico.ios", category: "health")

    init() {
        let config = URLSessionConfiguration.ephemeral
        config.httpShouldSetCookies = false
        config.httpCookieAcceptPolicy = .never
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        config.timeoutIntervalForRequest = 8
        config.timeoutIntervalForResource = 8
        session = URLSession(configuration: config)
        if let data = UserDefaults.standard.data(forKey: defaultsKey),
           let saved = try? JSONDecoder().decode([String: ServerCapabilities].self, from: data)
        {
            capabilities = saved
        } else {
            capabilities = [:]
        }
    }

    /// What a company's server offers, as last asked; none until asked (a plain web page, no bridge).
    func caps(_ companyId: String) -> ServerCapabilities { capabilities[companyId] ?? .none }

    /// Asks an address, following one domain-alias redirect to its canonical origin.
    func probe(_ origin: String) async -> Probe {
        let first = await ask(origin)
        if let target = Health.canonicalTarget(origin: origin, status: first.status, location: first.location) {
            let second = await ask(target)
            return Probe(origin: target, result: second.result)
        }
        return Probe(origin: origin, result: first.result)
    }

    /// Asks again for a company and keeps the answer. True when what the server offers changed, so its page should load
    /// again (a bridge appears or goes).
    @discardableResult
    func refresh(_ company: Company) async -> Bool {
        let generation = bump(company.id)
        let answer = await ask(company.origin)
        if case .failure = answer.result { log.error("health probe failed: status \(answer.status, privacy: .public)") }
        // A slow answer to an older ask must not bring back a bridge a newer answer withdrew.
        guard generations[company.id] == generation, case let .tico(caps) = answer.result else { return false }
        let previous = capabilities[company.id] ?? .none
        if capabilities[company.id] != caps { remember(company.id, caps) }
        return previous.bridge != caps.bridge || previous.nativeSignIn != caps.nativeSignIn
    }

    func remember(_ companyId: String, _ caps: ServerCapabilities) {
        capabilities[companyId] = caps
        persist()
    }

    func forget(_ companyId: String) {
        bump(companyId)
        capabilities[companyId] = nil
        persist()
    }

    @discardableResult
    private func bump(_ companyId: String) -> Int {
        let next = (generations[companyId] ?? 0) + 1
        generations[companyId] = next
        return next
    }

    private func persist() {
        if let data = try? JSONEncoder().encode(capabilities) { UserDefaults.standard.set(data, forKey: defaultsKey) }
    }

    private func ask(_ origin: String) async -> (status: Int, location: String?, result: HealthResult) {
        guard let url = URL(string: origin + "/healthz") else {
            return (0, nil, .failure("Could not reach \(Address.hostOf(origin))."))
        }
        var request = URLRequest(url: url)
        request.httpShouldHandleCookies = false
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        do {
            let (data, response) = try await session.data(for: request, delegate: NoRedirects.shared)
            guard let http = response as? HTTPURLResponse else { return (0, nil, .failure("Could not reach \(Address.hostOf(origin)).")) }
            let location = http.value(forHTTPHeaderField: "Location")
            return (http.statusCode, location, Health.classify(origin: origin, status: http.statusCode, location: location, body: data))
        } catch {
            return (0, nil, .failure("Could not reach \(Address.hostOf(origin))."))
        }
    }
}

/// Hands a redirect back as the answer instead of following it.
private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    static let shared = NoRedirects()

    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void)
    {
        completionHandler(nil)
    }
}
