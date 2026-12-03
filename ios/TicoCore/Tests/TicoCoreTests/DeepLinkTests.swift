import TicoCore
import XCTest

/// desktop/src/main/deeplink.test.ts, the "tico:// links" block of navigation.test.ts, and the iOS launchers' rules.
final class DeepLinkTests: XCTestCase {
    let one = [CompanyAddress(id: "cacme", origin: "https://acme.example")]
    let two = [CompanyAddress(id: "cacme", origin: "https://acme.tico.team"), CompanyAddress(id: "cbeta", origin: "https://beta.tico.team")]

    func parse(_ raw: String, _ companies: [CompanyAddress], _ active: String? = "cacme", policy: AddressPolicy = .release) -> DeepLink? {
        parseDeepLink(raw, companies: companies, activeId: active, policy: policy)
    }

    func testReadsTheOpenHostInAnyCase() {
        let u = enc("https://acme.example/next/tasks")
        let want = DeepLink.open(companyId: "cacme", url: "https://acme.example/next/tasks")
        XCTAssertEqual(parse("tico://open?u=\(u)", one), want)
        XCTAssertEqual(parse("tico://OPEN?u=\(u)", one), want)
        XCTAssertEqual(parse("tico://Open?u=\(u)", one), want)
    }

    func testPreservesHashFragmentsAlongsidePathAndQuery() {
        XCTAssertEqual(parse("tico://next/docs/123?tab=comments#section-2", one),
                       .open(companyId: "cacme", url: "https://acme.example/next/docs/123?tab=comments#section-2"))
        XCTAssertEqual(parse("tico://next/tasks#item-9", one), .open(companyId: "cacme", url: "https://acme.example/next/tasks#item-9"))
    }

    func testOpensAFullLinkInItsCompanyOrOffersToAddAnUnknownServer() {
        XCTAssertEqual(parse("tico://open?u=\(enc("https://beta.tico.team/threads/t1?x=1"))", two),
                       .open(companyId: "cbeta", url: "https://beta.tico.team/threads/t1?x=1"))
        XCTAssertEqual(parse("tico://open?u=\(enc("https://new.example/"))", two), .add(server: "https://new.example"))
        XCTAssertEqual(parse("tico://open?u=\(enc("javascript:alert(1)"))", two), .focus)
        // a link to its API (sign-out) or sign-in only brings that company forward
        XCTAssertEqual(parse("tico://open?u=\(enc("https://beta.tico.team/api/v2/logout"))", two), .open(companyId: "cbeta", url: nil))
        XCTAssertEqual(parse("tico://open?u=\(enc("https://beta.tico.team/auth/login"))", two), .open(companyId: "cbeta", url: nil))
    }

    func testNeverOpensALocalCopysTokenSignInLink() {
        let local = two + [CompanyAddress(id: "clocal", origin: "http://127.0.0.1:8766")]
        let link = "http://127.0.0.1:8766/api/v2/local-signin?token=t0k&next=/"
        // a debug build knows loopback servers, but only ever brings the company forward, never loads the token link
        XCTAssertEqual(parse("tico://open?u=\(enc(link))", local, policy: .debug), .open(companyId: "clocal", url: nil))
        // an unknown local copy: Add company with its origin only, never the token
        XCTAssertEqual(parse("tico://open?u=\(enc(link))", two, policy: .debug), .add(server: "http://127.0.0.1:8766"))
        // a release build takes no plain http at all
        XCTAssertEqual(parse("tico://open?u=\(enc(link))", local, policy: .release), .focus)
        XCTAssertEqual(parse("tico://open?u=\(enc("https://beta.tico.team/api/v2/local-signin?token=t0k"))", two), .open(companyId: "cbeta", url: nil))
        XCTAssertEqual(parse("tico://open?u=\(enc("https://new.example/api/v2/local-signin?token=t"))", two), .add(server: "https://new.example"))
    }

    func testMapsTicoPathOntoAPageOfTheActiveCompanyAndNeverOffIt() {
        XCTAssertEqual(parse("tico://meetings/abc", two), .open(companyId: "cacme", url: "https://acme.tico.team/meetings/abc"))
        let encoded = parse("tico://..%2F..%2Fapi/v2/logout", two)
        if case .open = encoded { XCTFail("encoded traversal opened a page") }
        let dots = parse("tico://a/../../api/v2/logout", two)
        if case let .open(_, url) = dots { XCTAssertFalse(url?.hasPrefix("https://acme.tico.team/api/") ?? false) }
        XCTAssertEqual(parse("tico://a/%2e%2e/api/v2/logout", two), .focus)
        XCTAssertEqual(parse("tico://api/v2/logout", two), .focus)
        XCTAssertEqual(parse("tico://auth/login", two), .focus)
        XCTAssertEqual(parse("tico:////evil.example/x", two), .open(companyId: "cacme", url: "https://acme.tico.team/evil.example/x"))
        XCTAssertEqual(parse("tico://", two), .focus)
        XCTAssertNil(parse("https://acme.tico.team/", two))
        XCTAssertNil(parse("tico://x/" + String(repeating: "a", count: 4100), two))
    }

    func testOpensALaunchersCompanyAndSendsAGoneOneToTheSwitcher() {
        XCTAssertEqual(parse("tico://open?company=cbeta", two), .open(companyId: "cbeta", url: nil))
        XCTAssertEqual(parse("tico://OPEN?company=cbeta", two, nil), .open(companyId: "cbeta", url: nil))
        XCTAssertEqual(parse("tico://open?company=cgone", two), .switcher)
        XCTAssertEqual(parse("tico://open?company=..%2Fx", two), .switcher)
        XCTAssertEqual(parse("tico://open?company=", two), .switcher)
        XCTAssertEqual(DeepLinks.companyLink("cbeta"), "tico://open?company=cbeta")
        XCTAssertEqual(parse(DeepLinks.companyLink("cacme"), two), .open(companyId: "cacme", url: nil))
    }

    func testRefusesTheSignInCallbackAndTheDesktopCallWindow() {
        XCTAssertEqual(parse("tico://signin#tico_code=abcdefgh1234", two), .focus)
        XCTAssertEqual(parse("tico://SIGNIN?next=/", two), .focus)
        XCTAssertEqual(parse("tico://signin/x", two), .focus)
        XCTAssertEqual(parse("tico://call/r1?window=1", two), .focus)
        XCTAssertEqual(parse("tico://open?u=\(enc("https://beta.tico.team/call/r1?window=1"))", two), .open(companyId: "cbeta", url: nil))
        XCTAssertEqual(parse("tico://call/r1?window=0", two), .open(companyId: "cacme", url: "https://acme.tico.team/call/r1?window=0"))
    }

    func testOnlyBringsTheAppForwardWithoutAnActiveCompany() {
        XCTAssertEqual(parse("tico://meetings/abc", two, nil), .focus)
        XCTAssertEqual(parse("tico://open", two), .focus)
    }
}
