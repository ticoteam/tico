import TicoCore
import XCTest

/// desktop/src/main/navigation.test.ts, with the iOS changes: native sign-in, Google's refusal, a files origin on a
/// different host.
final class NavigationTests: XCTestCase {
    let ctx = NavContext(origin: "https://acme.tico.team", others: [CompanyAddress(id: "cother", origin: "https://beta.tico.team")],
                         filesOrigin: "https://files.acme.example")

    func with(_ change: (inout NavContext) -> Void) -> NavContext {
        var c = ctx
        change(&c)
        return c
    }

    func testStaysOnTheCompanyOriginAndStartsASignInChainAtAuthLogin() {
        XCTAssertEqual(decideNavigation("https://acme.tico.team/tasks", ctx), .stay)
        XCTAssertEqual(decideNavigation("https://acme.tico.team/auth/login?next=/", ctx), .signIn)
    }

    func testHandsAuthLoginToTheSystemSheetOnANativeSignInServer() {
        let native = with { $0.nativeSignIn = true }
        XCTAssertEqual(decideNavigation("https://acme.tico.team/auth/login?next=/&prompt=select_account", native),
                       .nativeSignIn(url: "https://acme.tico.team/auth/login?next=/&prompt=select_account"))
        XCTAssertEqual(decideNavigation("https://acme.tico.team/auth/sign-in", native), .stay)
        XCTAssertEqual(decideNavigation("https://acme.tico.team/auth/callback", native), .stay)
    }

    func testKeepsTheWholeSignInChainInTheViewThenEndsItBackOnTheCompany() {
        XCTAssertEqual(decideNavigation("https://login.provider.example/authorize", ctx), .external(url: "https://login.provider.example/authorize"))
        XCTAssertEqual(decideNavigation("https://login.provider.example/authorize", with { $0.signingIn = true }), .stay)
        XCTAssertEqual(decideNavigation("http://login.provider.example/authorize", with { $0.signingIn = true }), .block)
        XCTAssertTrue(Navigation.signInOver("https://acme.tico.team/", origin: ctx.origin))
        XCTAssertFalse(Navigation.signInOver("https://acme.tico.team.evil.example/", origin: ctx.origin))
        XCTAssertTrue(Navigation.leftSignIn(from: "https://acme.tico.team/tasks", to: "https://acme.tico.team/flow", origin: ctx.origin))
        XCTAssertFalse(Navigation.leftSignIn(from: "https://acme.tico.team/auth/login", to: "https://acme.tico.team/flow", origin: ctx.origin))
    }

    func testExplainsGooglesRefusalInsteadOfShowingIt() {
        XCTAssertEqual(decideNavigation("https://accounts.google.com/o/oauth2/v2/auth", ctx), .explainGoogle)
        XCTAssertEqual(decideNavigation("https://accounts.google.com/o/oauth2/v2/auth", with { $0.signingIn = true }), .explainGoogle)
        XCTAssertEqual(decideNavigation("https://accounts.google.com.evil.example/", with { $0.signingIn = true }), .stay)
    }

    func testStartsSignInOnlyAtTheCloudflareAccessLoginForThisHost() {
        XCTAssertEqual(decideNavigation("https://team.cloudflareaccess.com/cdn-cgi/access/login/acme.tico.team?kid=1", ctx), .signIn)
        XCTAssertEqual(decideNavigation("https://team.cloudflareaccess.com/cdn-cgi/access/login/other.example", ctx),
                       .external(url: "https://team.cloudflareaccess.com/cdn-cgi/access/login/other.example"))
        XCTAssertEqual(decideNavigation("https://team.cloudflareaccess.com/cdn-cgi/access/logout", ctx),
                       .external(url: "https://team.cloudflareaccess.com/cdn-cgi/access/logout"))
        XCTAssertEqual(decideNavigation("https://team.cloudflareaccess.com/cdn-cgi/access/callback", with { $0.signingIn = true }), .stay)
        XCTAssertEqual(decideNavigation("https://cloudflareaccess.com.evil.example/cdn-cgi/access/login/acme.tico.team", ctx),
                       .external(url: "https://cloudflareaccess.com.evil.example/cdn-cgi/access/login/acme.tico.team"))
    }

    func testSwitchesToAnotherKnownCompanyAndNeverShowsTheFilesOriginTopLevel() {
        XCTAssertEqual(decideNavigation("https://beta.tico.team/flow", ctx), .switchTo(companyId: "cother", url: "https://beta.tico.team/flow"))
        XCTAssertEqual(decideNavigation("https://files.acme.example/page.html", ctx), .block)
    }

    func testStartsASignInChainOnlyAtTheExactSignInPath() {
        for path in ["/next/auth/login", "/x/auth/login", "/auth/login/", "/auth/loginx"] {
            XCTAssertEqual(decideNavigation("https://acme.tico.team\(path)", ctx), .stay, path)
            XCTAssertEqual(decideNavigation("https://acme.tico.team\(path)", with { $0.nativeSignIn = true }), .stay, path)
        }
    }

    func testKeepsCompaniesAndTheFilesOriginApartInTheMiddleOfASignInChainToo() {
        let chain = with { $0.signingIn = true }
        XCTAssertEqual(decideNavigation("https://beta.tico.team/", chain), .switchTo(companyId: "cother", url: "https://beta.tico.team/"))
        XCTAssertEqual(decideNavigation("https://files.acme.example/page.html", chain), .block)
    }

    func testOpensAnotherCompanyAtALinkOnlyWhenItIsOneOfItsAppPages() {
        for path in ["/api/v2/logout", "/auth/login?next=/", "/auth/signed-out", "/API/v2/logout", "/%61pi/v2/logout", "//api/v2/logout",
                     "/next/..%2Fapi/v2/logout", "/next/../api/v2/logout", "/call/r1?window=1"]
        {
            let raw = "https://beta.tico.team\(path)"
            XCTAssertEqual(decideNavigation(raw, ctx), .switchTo(companyId: "cother", url: nil), path)
            XCTAssertEqual(decideNewWindow(raw, ctx), .switchTo(companyId: "cother", url: nil), path)
            XCTAssertEqual(decideNavigation(raw, with { $0.signingIn = true }), .switchTo(companyId: "cother", url: nil), path)
        }
    }

    func testHandsSafariHttpsAndTheSystemMailLinksOnly() {
        XCTAssertEqual(decideNavigation("https://example.com/a", ctx), .external(url: "https://example.com/a"))
        XCTAssertEqual(decideNavigation("mailto:a@example.com", ctx), .external(url: "mailto:a@example.com"))
        for raw in ["http://example.com", "file:///etc/passwd", "javascript:alert(1)", "tel:123", "smb://host/share", "not a url", "tico://open?company=cother"] {
            XCTAssertEqual(decideNavigation(raw, ctx), .block, raw)
        }
    }

    func testRefusesAnHttpsLinkWithNoHostAsABrowserDoes() {
        for raw in ["https:example.com", "https:/x", "https://", "https:", "http:x", "HTTPS:evil.example/a"] {
            XCTAssertNil(WebURL(raw), raw)
            XCTAssertEqual(decideNavigation(raw, ctx), .block, raw)
            XCTAssertEqual(decideNewWindow(raw, ctx), .block, raw)
        }
        XCTAssertEqual(WebURL("https://[::1]/x")?.host, "[::1]")
        XCTAssertEqual(WebURL("mailto:a@example.com")?.host, "")
    }

    func testGivesNoPageANewWindow() {
        XCTAssertEqual(decideNewWindow("https://example.com/", ctx), .external(url: "https://example.com/"))
        XCTAssertEqual(decideNewWindow("https://beta.tico.team/", ctx), .switchTo(companyId: "cother", url: "https://beta.tico.team/"))
        XCTAssertEqual(decideNewWindow("about:blank", ctx), .block)
        XCTAssertEqual(decideNewWindow("data:text/html,hi", ctx), .block)
    }

    func testOpensTheCompanysOwnAddressInItsOwnViewWhenAskedForANewWindow() {
        // Safari has none of the company's cookie: the file or page would answer 401 there
        XCTAssertEqual(decideNewWindow("https://acme.tico.team/api/v2/files/f1/download", ctx), .stay)
        XCTAssertEqual(decideNewWindow("https://acme.tico.team/tasks/t1", ctx), .stay)
        XCTAssertEqual(decideNewWindow("https://acme.tico.team/auth/login?next=/", ctx), .signIn)
        XCTAssertEqual(decideNewWindow("https://acme.tico.team/auth/login?next=/", with { $0.nativeSignIn = true }),
                       .nativeSignIn(url: "https://acme.tico.team/auth/login?next=/"))
        // only the exact origin: another port, scheme or a look-alike host is not the company
        XCTAssertEqual(decideNewWindow("https://acme.tico.team:8443/x", ctx), .external(url: "https://acme.tico.team:8443/x"))
        XCTAssertEqual(decideNewWindow("http://acme.tico.team/x", ctx), .block)
        XCTAssertEqual(decideNewWindow("https://acme.tico.team.evil.example/x", ctx), .external(url: "https://acme.tico.team.evil.example/x"))
    }

    func testDownloadsWhatTheMainFrameCannotShowOrIsSentAsAFile() {
        XCTAssertTrue(Navigation.isDownload(canShowMIMEType: false, contentDisposition: nil))
        XCTAssertTrue(Navigation.isDownload(canShowMIMEType: true, contentDisposition: #"attachment; filename="tico-statement-2026-11.csv""#))
        XCTAssertTrue(Navigation.isDownload(canShowMIMEType: true, contentDisposition: "  Attachment"))
        XCTAssertFalse(Navigation.isDownload(canShowMIMEType: true, contentDisposition: #"inline; filename="attachment.pdf""#))
        XCTAssertFalse(Navigation.isDownload(canShowMIMEType: true, contentDisposition: "attachments"))
        XCTAssertFalse(Navigation.isDownload(canShowMIMEType: true, contentDisposition: nil))
    }

    func testDownloadsOnlyTheCompanysOwnFilesAndWhatThePageMade() {
        XCTAssertTrue(Navigation.downloadAllowed("https://acme.tico.team/api/v2/billing/statements/2026-11.csv", origin: ctx.origin))
        XCTAssertTrue(Navigation.downloadAllowed("blob:https://acme.tico.team/4f1c-9a", origin: ctx.origin))
        XCTAssertTrue(Navigation.downloadAllowed("data:text/csv,a,b", origin: ctx.origin))
        XCTAssertFalse(Navigation.downloadAllowed("blob:https://evil.example/4f1c-9a", origin: ctx.origin))
        XCTAssertFalse(Navigation.downloadAllowed("https://files.acme.example/x.csv", origin: ctx.origin))
        XCTAssertFalse(Navigation.downloadAllowed("file:///etc/passwd", origin: ctx.origin))
    }

    func testNamesADownloadAsOneVisibleFile() {
        XCTAssertEqual(Navigation.downloadFileName("tico-statement-2026-11.csv"), "tico-statement-2026-11.csv")
        XCTAssertEqual(Navigation.downloadFileName("../../etc/passwd"), "etcpasswd")
        XCTAssertEqual(Navigation.downloadFileName(".hidden"), "hidden")
        XCTAssertEqual(Navigation.downloadFileName("a\\b:c\u{0}d.pdf"), "abcd.pdf")
        XCTAssertEqual(Navigation.downloadFileName("  "), "download")
        let long = Navigation.downloadFileName(String(repeating: "x", count: 300) + ".pdf")
        XCTAssertEqual(long.count, 120)
        XCTAssertTrue(long.hasSuffix(".pdf"))
    }

    func testOpensAFilesOriginPageInSafariWhenAskedForANewWindow() {
        let page = "https://files.acme.example/visuals/tok"
        XCTAssertEqual(decideNewWindow(page, ctx), .external(url: page))
        XCTAssertEqual(decideNavigation(page, ctx), .block)
    }

    func testLetsTheFilesOriginAndTheVisualsRedirectLoadInFrames() {
        XCTAssertTrue(Navigation.subframeAllowed("https://files.acme.example/visuals/tok"))
        XCTAssertTrue(Navigation.subframeAllowed("https://acme.tico.team/visuals/tok"))
        XCTAssertTrue(Navigation.subframeAllowed("about:srcdoc"))
        XCTAssertFalse(Navigation.subframeAllowed("tico://open?company=cother"))
        XCTAssertFalse(Navigation.subframeAllowed("javascript:alert(1)"))
    }

    func testTakesAFilesOriginOnlyOnAnotherHost() {
        XCTAssertEqual(filesOrigin("https://files.acme.example", companyOrigin: ctx.origin), "https://files.acme.example")
        XCTAssertEqual(filesOrigin("https://files.acme.example/", companyOrigin: ctx.origin), "https://files.acme.example")
        XCTAssertNil(filesOrigin("https://acme.tico.team:8443", companyOrigin: ctx.origin))
        XCTAssertNil(filesOrigin("https://acme.tico.team", companyOrigin: ctx.origin))
        XCTAssertNil(filesOrigin("http://127.0.0.1:9000", companyOrigin: ctx.origin, policy: .release))
        XCTAssertEqual(filesOrigin("http://127.0.0.1:9000", companyOrigin: "http://localhost:8765", policy: .debug), "http://127.0.0.1:9000")
        XCTAssertNil(filesOrigin("https://u:p@files.example", companyOrigin: ctx.origin))
    }

    func testOnlyTheActiveCompanyCanAskForLiveAudioWhileNativeCallsAreIdle() {
        func mayAsk(_ origin: String? = "https://acme.tico.team", main: Bool = true, active: Bool = true,
                    busy: Bool = false, microphone: Bool = true, bridge: Bool = true) -> Bool {
            Navigation.mediaCaptureAllowed(requestingOrigin: origin, isMainFrame: main, companyOrigin: ctx.origin,
                                           nativeCalls: bridge, liveAudio: microphone, activePage: active, callBusy: busy)
        }
        XCTAssertTrue(mayAsk())
        XCTAssertFalse(mayAsk(nil))
        XCTAssertFalse(mayAsk("https://files.acme.example"))
        XCTAssertFalse(mayAsk(main: false))
        XCTAssertFalse(mayAsk(active: false))
        XCTAssertFalse(mayAsk(busy: true))
        XCTAssertFalse(mayAsk(microphone: false))
        XCTAssertTrue(mayAsk(microphone: false, bridge: false))
        XCTAssertFalse(mayAsk(busy: true, bridge: false))
        XCTAssertFalse(mayAsk(main: false, bridge: false))
    }
}

/// desktop/src/main/address.test.ts and health.ts's classification.
final class AddressTests: XCTestCase {
    func testTakesACloudNameAHostOrAPastedLinkAndKeepsOnlyTheOrigin() {
        XCTAssertEqual(checkAddress("acme", policy: .release), .ok(origin: "https://acme.tico.team"))
        XCTAssertEqual(checkAddress(" tico.example.com ", policy: .release), .ok(origin: "https://tico.example.com"))
        XCTAssertEqual(checkAddress("https://acme.tico.team/tasks/eng?chat=1#x", policy: .release), .ok(origin: "https://acme.tico.team"))
        XCTAssertEqual(checkAddress("https://tico.example.com:8443", policy: .release), .ok(origin: "https://tico.example.com:8443"))
        XCTAssertEqual(checkAddress("HTTPS://Acme.Tico.Team:443/", policy: .release), .ok(origin: "https://acme.tico.team"))
    }

    func testAllowsPlainHTTPOnlyForThisDeviceAndOnlyInADebugBuild() {
        XCTAssertEqual(checkAddress("http://127.0.0.1:8765", policy: .debug), .ok(origin: "http://127.0.0.1:8765"))
        XCTAssertEqual(checkAddress("http://localhost:8765/next/", policy: .debug), .ok(origin: "http://localhost:8765"))
        XCTAssertEqual(checkAddress("http://[::1]:8765/", policy: .debug), .ok(origin: "http://[::1]:8765"))
        XCTAssertFalse(checkAddress("http://tico.example.com", policy: .debug).isOK)
        XCTAssertFalse(checkAddress("http://127.0.0.1:8765", policy: .release).isOK)
        XCTAssertFalse(checkAddress("http://localhost:8765", policy: .release).isOK)
        XCTAssertFalse(checkAddress("http://127.0.0.1.evil.example", policy: .debug).isOK)
    }

    func testRefusesOtherSchemesCredentialsAndJunk() {
        for bad in ["", "ftp://tico.example.com", "file:///etc/passwd", "javascript:alert(1)", "https://u:p@tico.example.com", "https://", "https://a b.example"] {
            XCTAssertFalse(checkAddress(bad, policy: .debug).isOK, bad)
        }
        XCTAssertFalse(checkAddress(String(repeating: "x", count: 3000), policy: .debug).isOK)
    }

    func testKnowsTheAppsOwnPages() {
        let origin = "https://acme.tico.team"
        XCTAssertEqual(Address.appURL(origin), "https://acme.tico.team/")
        XCTAssertTrue(isPageUrl("https://acme.tico.team/tasks", origin: origin))
        XCTAssertTrue(isPageUrl("https://acme.tico.team/next/tasks", origin: origin))
        XCTAssertTrue(isPageUrl("https://ACME.tico.team:443/tasks", origin: origin))
        XCTAssertFalse(isPageUrl("https://acme.tico.team/api/v2/logout", origin: origin))
        XCTAssertFalse(isPageUrl("https://acme.tico.team/auth/login", origin: origin))
        XCTAssertFalse(isPageUrl("https://acme.tico.team/x/%2e%2e/api/v2/logout", origin: origin))
        XCTAssertFalse(isPageUrl("https://evil.example/", origin: origin))
        XCTAssertEqual(hostOf("https://acme.tico.team:8443"), "acme.tico.team:8443")
        XCTAssertEqual(hostOf("nonsense"), "nonsense")
    }

    func testPassesATicoHealthAnswerAndReadsItsCapabilities() {
        let origin = "https://acme.tico.team"
        let body = Data(#"{"ok":true,"service":"tico","native_bridge":1,"native_sign_in":true,"release":"2026.12.1"}"#.utf8)
        XCTAssertEqual(Health.classify(origin: origin, status: 200, location: nil, body: body),
                       .tico(ServerCapabilities(nativeBridge: 1, nativeSignIn: true, release: "2026.12.1")))
        // an older server: no bridge, no native sign-in, a plain web page
        let old = Data(#"{"ok":true,"service":"tico"}"#.utf8)
        XCTAssertEqual(Health.classify(origin: origin, status: 200, location: nil, body: old), .tico(.none))
        XCTAssertFalse(ServerCapabilities.none.bridge)
        let odd = Data(#"{"service":"tico","native_bridge":true,"native_sign_in":1}"#.utf8)
        XCTAssertEqual(Health.classify(origin: origin, status: 200, location: nil, body: odd), .tico(.none))
        XCTAssertEqual(Health.classify(origin: origin, status: 302, location: "https://team.cloudflareaccess.com/cdn-cgi/access/login/acme.tico.team?kid=1", body: nil),
                       .accessLogin)
    }

    func testKeepsAPageAcrossAServerReleaseButNotAcrossWhatItOffers() {
        let page = ServerCapabilities(nativeBridge: 1, nativeSignIn: true, release: "2026.12.1")
        XCTAssertTrue(page.samePage(as: ServerCapabilities(nativeBridge: 1, nativeSignIn: true, release: "2026.12.2")))
        XCTAssertTrue(page.samePage(as: ServerCapabilities(nativeBridge: 1, nativeSignIn: true)))
        XCTAssertFalse(page.samePage(as: ServerCapabilities(nativeBridge: 2, nativeSignIn: true, release: "2026.12.1")))
        XCTAssertFalse(page.samePage(as: ServerCapabilities(nativeBridge: 1, nativeSignIn: false, release: "2026.12.1")))
    }

    func testFailsAnythingElse() {
        let origin = "https://acme.tico.team"
        XCTAssertEqual(Health.classify(origin: origin, status: 200, location: nil, body: Data(#"{"service":"other"}"#.utf8)),
                       .failure("acme.tico.team did not answer as a Tico server."))
        XCTAssertNotEqual(Health.classify(origin: origin, status: 302, location: "https://evil.example/cdn-cgi/access/login/x", body: nil), .accessLogin)
        XCTAssertEqual(Health.classify(origin: origin, status: 500, location: nil, body: nil), .failure("acme.tico.team did not answer as a Tico server."))
    }

    func testFollowsADomainAliasToItsCanonicalOriginOnly() {
        let alias = "https://old.acme.example"
        XCTAssertEqual(Health.canonicalTarget(origin: alias, status: 308, location: "https://acme.tico.team/healthz", policy: .release), "https://acme.tico.team")
        XCTAssertNil(Health.canonicalTarget(origin: alias, status: 302, location: "https://acme.tico.team/elsewhere", policy: .release))
        XCTAssertNil(Health.canonicalTarget(origin: alias, status: 302, location: "http://acme.tico.team/healthz", policy: .release))
        XCTAssertNil(Health.canonicalTarget(origin: alias, status: 302, location: "/healthz", policy: .release))
        XCTAssertNil(Health.canonicalTarget(origin: alias, status: 200, location: "https://acme.tico.team/healthz", policy: .release))
        XCTAssertNil(Health.canonicalTarget(origin: alias, status: 302, location: "https://u:p@acme.tico.team/healthz", policy: .release))
    }
}
