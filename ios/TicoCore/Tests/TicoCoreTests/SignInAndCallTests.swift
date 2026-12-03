import TicoCore
import XCTest

final class NativeSignInTests: XCTestCase {
    func testDerivesTheS256ChallengeOfRFC7636() {
        XCTAssertEqual(PKCE.challenge(for: "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"), "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")
        let v = PKCE.verifier()
        XCTAssertEqual(v.count, 43)
        XCTAssertNotEqual(v, PKCE.verifier())
    }

    func testBuildsTheLoginAddressWithTheFixedCallbackAndAForwardedPrompt() {
        let url = NativeSignIn.loginURL(origin: "https://acme.tico.team", challenge: "abc", prompt: "select_account")
        XCTAssertEqual(url, "https://acme.tico.team/auth/login?next=tico%3A%2F%2Fsignin&code_challenge=abc&code_challenge_method=S256&prompt=select_account")
        let parsed = WebURL(url)!
        XCTAssertEqual(parsed.queryValue("next"), "tico://signin")
        XCTAssertNil(WebURL(NativeSignIn.loginURL(origin: "https://acme.tico.team", challenge: "abc", prompt: "evil"))!.queryValue("prompt"))
        XCTAssertEqual(NativeSignIn.prompt(fromLoginURL: "https://acme.tico.team/auth/login?prompt=select_account&next=/"), "select_account")
        XCTAssertNil(NativeSignIn.prompt(fromLoginURL: "https://acme.tico.team/auth/login?prompt=x"))
    }

    func testReadsOnlyTheSignInCallback() {
        XCTAssertEqual(NativeSignIn.parseCallback("tico://signin#tico_code=Abc_123-xyz"), .code("Abc_123-xyz"))
        XCTAssertEqual(NativeSignIn.parseCallback("tico://signin#error=not_on_roster"), .error(.notOnRoster))
        XCTAssertEqual(NativeSignIn.parseCallback("tico://signin#error=unavailable"), .error(.unavailable))
        XCTAssertEqual(NativeSignIn.parseCallback("tico://signin#error=whatever"), .error(.failed))
        for bad in ["tico://signin?tico_code=Abc_123-xyz", "tico://open#tico_code=Abc_123-xyz", "https://signin#tico_code=Abc_123-xyz",
                    "tico://signin/x#tico_code=Abc_123-xyz", "tico://signin#tico_code=a\"b", "tico://signin#tico_code=short", "tico://signin"]
        {
            XCTAssertEqual(NativeSignIn.parseCallback(bad), .invalid, bad)
        }
        XCTAssertEqual(String(decoding: NativeSignIn.sessionBody(code: "c+1", verifier: "v/2"), as: UTF8.self), "code=c%2B1&code_verifier=v%2F2")
    }

    func testCountsSignedInOnlyWhenThePageSaysSo() {
        var flow = SignInFlow()
        XCTAssertEqual(flow.handle(.start(companyId: "ctidy", prompt: nil)) { "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk" },
                       [.openSheet(companyId: "ctidy", challenge: "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM", prompt: nil, authGen: 1)])
        // one sheet at a time
        XCTAssertEqual(flow.handle(.start(companyId: "chotmic", prompt: nil)), [])
        XCTAssertEqual(flow.handle(.callback(.code("code1234"), authGen: 1)),
                       [.postSession(companyId: "ctidy", code: "code1234", verifier: "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk", authGen: 1), .startTimer(authGen: 1)])
        // a replayed callback never redeems twice
        XCTAssertEqual(flow.handle(.callback(.code("code1234"), authGen: 1)), [])
        // a page reporting signed out, or another company's page, proves nothing
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "ctidy", signedOut: true)), [])
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "chotmic", signedOut: false)), [])
        XCTAssertEqual(flow.handle(.sessionLoaded(authGen: 1)), [])
        XCTAssertEqual(flow.phase, .checking)
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "ctidy", signedOut: false)), [.signedIn(companyId: "ctidy")])
        XCTAssertEqual(flow.phase, .signedIn)
        // a late timer from that attempt changes nothing
        XCTAssertEqual(flow.handle(.timeout(authGen: 1)), [])
    }

    func testRevokesAnUnconfirmedSessionAfterFifteenSeconds() {
        var flow = SignInFlow()
        _ = flow.handle(.start(companyId: "ctidy", prompt: nil))
        _ = flow.handle(.callback(.code("code1234"), authGen: 1))
        _ = flow.handle(.sessionLoaded(authGen: 1))
        XCTAssertEqual(flow.handle(.timeout(authGen: 1)), [.revoke(companyId: "ctidy"), .showError(companyId: "ctidy", .failed)])
        XCTAssertEqual(flow.phase, .failed(.failed))
        // the counterexample the model found: retry, cancel, then a late report from the old attempt
        _ = flow.handle(.dismissError)
        _ = flow.handle(.start(companyId: "ctidy", prompt: "select_account"))
        XCTAssertEqual(flow.authGen, 2)
        _ = flow.handle(.sheetCancelled(authGen: 2))
        XCTAssertEqual(flow.phase, .idle)
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "ctidy", signedOut: false)), [])
        XCTAssertNotEqual(flow.phase, .signedIn)
    }

    func testShowsTheServersErrorAndDropsAStaleAttempt() {
        var flow = SignInFlow()
        _ = flow.handle(.start(companyId: "chotmic", prompt: nil))
        XCTAssertEqual(flow.handle(.callback(.error(.notOnRoster), authGen: 7)), [])
        XCTAssertEqual(flow.handle(.callback(.error(.notOnRoster), authGen: 1)), [.showError(companyId: "chotmic", .notOnRoster)])
        XCTAssertFalse(flow.inFlight)
        XCTAssertEqual(flow.handle(.start(companyId: "chotmic", prompt: "select_account")).count, 1)
        XCTAssertEqual(flow.handle(.callback(.invalid, authGen: 2)), [.showError(companyId: "chotmic", .failed)])
    }
}

final class CallMachineTests: XCTestCase {
    func testRunsACallFromJoinToReady() {
        var call = CallMachine()
        XCTAssertEqual(call.webPhase, "idle")
        XCTAssertTrue(call.handle(.join(callId: "r1", companyId: "ctidy", muted: true)))
        XCTAssertEqual(call.webPhase, "joining")
        XCTAssertFalse(call.handle(.join(callId: "r2", companyId: "chotmic", muted: false)))
        call.handle(.audioActivated)
        call.handle(.connected(at: 100))
        XCTAssertEqual(call.webPhase, "live")
        XCTAssertTrue(call.muted)
        call.handle(.setMuted(false))
        call.handle(.networkDropped)
        XCTAssertEqual(call.webPhase, "reconnecting")
        call.handle(.reconnected)
        XCTAssertFalse(call.muted)
        call.handle(.hangUp)
        XCTAssertEqual(call.webPhase, "ended")
        call.handle(.audioDeactivated)
        call.handle(.released)
        XCTAssertEqual(call.phase, .ready)
        XCTAssertFalse(call.audioActive)
        XCTAssertNil(call.callId)
    }

    func testEndsForGoodWhenTheSamePersonJoinsFromTheDesktop() {
        var call = CallMachine()
        call.handle(.join(callId: "r1", companyId: "ctidy", muted: false))
        call.handle(.connected(at: 1))
        XCTAssertEqual(CallEndReason.fromLiveKit(errorCode: 500), .takenOver)
        call.handle(.ended(.fromLiveKit(errorCode: 500)))
        XCTAssertTrue(call.endReason!.byServer)
        XCTAssertFalse(call.handle(.reconnected))
        XCTAssertFalse(call.handle(.networkDropped))
        XCTAssertEqual(call.phase, .ending)
        XCTAssertEqual(CallEndReason.fromLiveKit(errorCode: 503), .roomDeleted)
        XCTAssertEqual(CallEndReason.fromLiveKit(errorCode: nil), .lost)
        XCTAssertEqual(CallEndReason.lost.webPhase, "lost")
    }

    func testTimesOutOnlyWhileConnectingAndKeepsCallsOffTheReadyPhase() {
        var call = CallMachine()
        XCTAssertFalse(call.handle(.connectTimeout))
        XCTAssertFalse(call.handle(.audioActivated))
        call.handle(.pageAttached(true))
        XCTAssertFalse(call.pageAttached)
        call.handle(.micRefused)
        XCTAssertEqual(call.webPhase, "mic-refused")
        call.handle(.join(callId: "r1", companyId: "ctidy", muted: false))
        call.handle(.pageAttached(true))
        XCTAssertTrue(call.pageAttached)
        // the page's web content is gone; the call is not
        call.handle(.pageAttached(false))
        XCTAssertEqual(call.phase, .connecting)
        call.handle(.connectTimeout)
        XCTAssertEqual(call.endReason, .timeout)
        XCTAssertEqual(call.webPhase, "lost")
    }

    func testSendsLevelsAtMostTenTimesASecondAndOnlyWhileWatched() {
        var throttle = LevelThrottle()
        XCTAssertTrue(throttle.allow(at: 0, watching: true, foreground: true))
        XCTAssertFalse(throttle.allow(at: 0.05, watching: true, foreground: true))
        XCTAssertTrue(throttle.allow(at: 0.1, watching: true, foreground: true))
        XCTAssertFalse(throttle.allow(at: 5, watching: false, foreground: true))
        XCTAssertFalse(throttle.allow(at: 5, watching: true, foreground: false))
    }
}

final class WebURLTests: XCTestCase {
    func testNormalisesLikeABrowser() {
        let url = WebURL("HTTPS://Acme.Tico.Team:443/a/./b/../c?x=1#y")!
        XCTAssertEqual(url.origin, "https://acme.tico.team")
        XCTAssertEqual(url.href, "https://acme.tico.team/a/c?x=1#y")
        XCTAssertEqual(WebURL("https://acme.tico.team")!.href, "https://acme.tico.team/")
        XCTAssertEqual(WebURL("http://[::1]:8765/x")!.origin, "http://[::1]:8765")
        XCTAssertNil(WebURL("mailto:a@example.com")!.origin)
        XCTAssertNil(WebURL("not a url"))
        XCTAssertEqual(WebURL("https://x.example/?a=1&a=2&b=c+d%20e")!.queryValues("a"), ["1", "2"])
        XCTAssertEqual(WebURL("https://x.example/?a=1&a=2&b=c+d%20e")!.queryValue("b"), "c d e")
    }
}
