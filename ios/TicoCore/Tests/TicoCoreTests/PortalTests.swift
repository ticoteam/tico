import TicoCore
import XCTest

/// desktop/src/main/portal.test.ts and the "Tico Cloud sign-in" block of companies.test.ts.
final class PortalTests: XCTestCase {
    func done(_ portal: String, _ issuer: String, _ org: String) -> String {
        "\(portal)/desktop/orgs/done?issuer=\(enc(issuer))&org=\(enc(org))"
    }

    func testAcceptsEveryLoopbackHostAsIssuerOnThePortalHostInADebugBuild() {
        for host in ["localhost", "127.0.0.1", "[::1]"] {
            let portal = "http://\(host):8000"
            XCTAssertEqual(
                parsePicks(portal, done(portal, "\(portal)/", "http://\(host):8001"), policy: .debug),
                Picks(issuer: portal, servers: ["http://\(host):8001"]), host
            )
        }
    }

    func testAReleaseBuildRefusesALoopbackPortal() {
        let portal = "http://127.0.0.1:8000"
        XCTAssertNil(parsePicks(portal, done(portal, "\(portal)/", "http://127.0.0.1:8001"), policy: .release))
    }

    func testStillRefusesThePortalHostAsIssuerOffLoopback() {
        let portal = "https://portal.example"
        XCTAssertNil(parsePicks(portal, done(portal, "\(portal)/", "https://acme.example"), policy: .debug))
    }

    let cloud = "https://app.tico.dev"

    func testReadsThePicksFromTheDonePage() {
        let raw = "\(cloud)/desktop/orgs/done?issuer=\(enc("https://accounts.tico.team"))&org=\(enc("https://acme.tico.team/"))&org=\(enc("https://acme.tico.team"))&org=\(enc("http://evil.example"))"
        XCTAssertEqual(parsePicks(cloud, raw, policy: .release), Picks(issuer: "https://accounts.tico.team", servers: ["https://acme.tico.team"]))
        XCTAssertEqual(parsePicks(cloud, raw, policy: .debug), Picks(issuer: "https://accounts.tico.team", servers: ["https://acme.tico.team"]))
    }

    func testRefusesAMissingDoubledGoogleOrPortalIssuerAndAnotherPage() {
        let at = { (q: String) in "\(self.cloud)/desktop/orgs/done?\(q)" }
        for policy in [AddressPolicy.release, .debug] {
            XCTAssertNil(parsePicks(cloud, at("org=https%3A%2F%2Facme.tico.team"), policy: policy))
            XCTAssertNil(parsePicks(cloud, at("issuer=https%3A%2F%2Fa.example&issuer=https%3A%2F%2Fb.example"), policy: policy))
            XCTAssertNil(parsePicks(cloud, at("issuer=https%3A%2F%2Faccounts.google.com"), policy: policy))
            XCTAssertNil(parsePicks(cloud, at("issuer=https%3A%2F%2Fapp.tico.dev"), policy: policy))
            XCTAssertNil(parsePicks(cloud, at("issuer=https%3A%2F%2Fa.example%2Fpath"), policy: policy))
            XCTAssertNil(parsePicks(cloud, "https://evil.example/desktop/orgs/done?issuer=https%3A%2F%2Fa.example", policy: policy))
        }
    }

    func testTakesADonePageOnlyWhenThePortalsOwnPageAskedForIt() {
        let raw = "\(cloud)/desktop/orgs/done?issuer=\(enc("https://accounts.tico.team"))&org=\(enc("https://acme.tico.team"))"
        XCTAssertTrue(Portal.doneFromPortal(cloud, raw, initiatorOrigin: cloud, from: "\(cloud)/desktop/orgs"))
        XCTAssertFalse(Portal.doneFromPortal(cloud, raw, initiatorOrigin: "https://evil.example", from: "https://evil.example/x"))
        XCTAssertFalse(Portal.doneFromPortal(cloud, raw, initiatorOrigin: cloud, from: "https://evil.example/redirect"))
        XCTAssertFalse(Portal.doneFromPortal(cloud, raw, initiatorOrigin: "https://evil.example", from: "\(cloud)/desktop/orgs"))
        XCTAssertFalse(Portal.doneFromPortal(cloud, raw, initiatorOrigin: nil, from: "\(cloud)/desktop/orgs"))
        XCTAssertFalse(Portal.doneFromPortal(cloud, raw, initiatorOrigin: cloud, from: nil))
        XCTAssertFalse(Portal.doneFromPortal(cloud, "\(cloud)/desktop/orgs", initiatorOrigin: cloud, from: "\(cloud)/desktop/orgs"))
    }

    func testPortalOriginFallsBackToCloud() {
        XCTAssertEqual(Portal.origin(env: nil), "https://app.tico.dev")
        XCTAssertEqual(Portal.origin(env: "ftp://x", policy: .release), "https://app.tico.dev")
        XCTAssertEqual(Portal.origin(env: "https://portal.example/x", policy: .release), "https://portal.example")
        XCTAssertEqual(Portal.page("https://app.tico.dev"), "https://app.tico.dev/desktop/orgs")
    }
}

func enc(_ s: String) -> String {
    var allowed = CharacterSet.alphanumerics
    allowed.insert(charactersIn: "-_.!~*'()")
    return s.addingPercentEncoding(withAllowedCharacters: allowed)!
}
