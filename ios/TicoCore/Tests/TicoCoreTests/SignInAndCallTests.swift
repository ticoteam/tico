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
        XCTAssertEqual(NativeSignIn.prompt(fromLoginURL: "https://acme.tico.team/auth/login?fresh=1"), "select_account")
        XCTAssertNil(NativeSignIn.prompt(fromLoginURL: "https://acme.tico.team/auth/login?fresh=0"))
        XCTAssertNil(NativeSignIn.prompt(fromLoginURL: "https://acme.tico.team/auth/login?prompt=x"))
    }

    func testReadsOnlyTheSignInCallback() {
        XCTAssertEqual(NativeSignIn.parseCallback("tico://signin#tico_code=Abc_123-xyz"), .code("Abc_123-xyz"))
        XCTAssertEqual(NativeSignIn.parseCallback("tico://signin#error=not_on_roster"), .error(.notOnRoster, email: nil))
        XCTAssertEqual(NativeSignIn.parseCallback("tico://signin#error=not_on_roster&email=chris%40tico.team"),
                       .error(.notOnRoster, email: "chris@tico.team"))
        XCTAssertEqual(NativeSignIn.parseCallback("tico://signin#error=unavailable"), .error(.unavailable, email: nil))
        XCTAssertEqual(NativeSignIn.parseCallback("tico://signin#error=whatever"), .error(.failed, email: nil))
        XCTAssertEqual(Portal.switchAccountPage("https://app.tico.dev"),
                       "https://app.tico.dev/auth/login?next=%2Fdesktop%2Forgs&prompt=select_account")
        for bad in ["tico://signin?tico_code=Abc_123-xyz", "tico://open#tico_code=Abc_123-xyz", "https://signin#tico_code=Abc_123-xyz",
                    "tico://signin/x#tico_code=Abc_123-xyz", "tico://signin#tico_code=a\"b", "tico://signin#tico_code=short", "tico://signin"]
        {
            XCTAssertEqual(NativeSignIn.parseCallback(bad), .invalid, bad)
        }
        XCTAssertEqual(String(decoding: NativeSignIn.sessionBody(code: "c+1", verifier: "v/2"), as: UTF8.self), "code=c%2B1&code_verifier=v%2F2")
    }

    func testSessionRequestSetsOriginAndNativeHeader() {
        let req = NativeSignIn.sessionRequest(origin: "https://ticoteam.tico.team", code: "c+1", verifier: "v/2", next: "/tasks")
        XCTAssertEqual(req?.url?.absoluteString, "https://ticoteam.tico.team/auth/session")
        XCTAssertEqual(req?.httpMethod, "POST")
        XCTAssertEqual(req?.value(forHTTPHeaderField: "Content-Type"), "application/x-www-form-urlencoded")
        XCTAssertEqual(req?.value(forHTTPHeaderField: NativeSignIn.header), "1")
        XCTAssertEqual(req?.value(forHTTPHeaderField: "Origin"), "https://ticoteam.tico.team")
        XCTAssertEqual(req?.httpBody.map { String(decoding: $0, as: UTF8.self) }, "code=c%2B1&code_verifier=v%2F2&next=%2Ftasks")
    }

    func testRevokesThroughTheServersRealSignOut() {
        // backend/auth.py LOGOUT_PATH; there is no /auth/logout
        XCTAssertEqual(NativeSignIn.logoutPath, "/api/v2/logout")
        let origin = "https://acme.tico.team"
        XCTAssertTrue(NativeSignIn.revokeFollows(origin + NativeSignIn.logoutPath, origin: origin))
        XCTAssertTrue(NativeSignIn.revokeFollows(origin + "/cdn-cgi/access/logout", origin: origin))
        // what comes after the sign-out never loads in the revoking view: no page, no new sign-in, no other origin
        for after in [origin + "/", origin + "/auth/login?next=/", origin + "/auth/signed-out", "https://evil.example/api/v2/logout",
                      "https://accounts.google.com/o/oauth2/auth", "http://acme.tico.team/api/v2/logout"]
        {
            XCTAssertFalse(NativeSignIn.revokeFollows(after, origin: origin), after)
        }
    }

    func testCarriesADeepLinksNextThroughSignIn() {
        let login = "https://acme.tico.team/auth/login?next=%2Fthreads%2F42%3Ftab%3Dfiles&prompt=select_account"
        XCTAssertEqual(NativeSignIn.next(fromLoginURL: login), "/threads/42?tab=files")
        // only a path on the company's own origin, as backend/oidc.py safe_next takes it
        for bad in ["https://evil.example/", "//evil.example/x", "/\\evil.example", "/", "/auth/login", "/a b", "javascript:alert(1)", "threads/1"] {
            XCTAssertNil(NativeSignIn.safeNext(bad), bad)
        }
        XCTAssertNil(NativeSignIn.next(fromLoginURL: "https://acme.tico.team/auth/login?next=%2F%2Fevil.example"))
        XCTAssertNil(NativeSignIn.next(fromLoginURL: "https://acme.tico.team/auth/login"))

        var flow = SignInFlow()
        _ = flow.handle(.start(companyId: "ctidy", prompt: "select_account", next: "/threads/42?tab=files")) { "verifier" }
        XCTAssertEqual(flow.handle(.callback(.code("code1234"), authGen: 1)),
                       [.postSession(companyId: "ctidy", code: "code1234", verifier: "verifier", next: "/threads/42?tab=files", authGen: 1),
                        .startTimer(authGen: 1, seconds: NativeSignIn.finishTimeout)])
        XCTAssertEqual(String(decoding: NativeSignIn.sessionBody(code: "code1234", verifier: "verifier", next: "/threads/42?tab=files"), as: UTF8.self),
                       "code=code1234&code_verifier=verifier&next=%2Fthreads%2F42%3Ftab%3Dfiles")
        // an unsafe next never reaches the server, and a later attempt does not inherit an earlier one's
        XCTAssertEqual(String(decoding: NativeSignIn.sessionBody(code: "code1234", verifier: "v", next: "//evil.example"), as: UTF8.self),
                       "code=code1234&code_verifier=v")
        _ = flow.handle(.timeout(authGen: 1))
        _ = flow.handle(.dismissError)
        _ = flow.handle(.start(companyId: "ctidy", prompt: nil)) { "verifier2" }
        XCTAssertEqual(flow.handle(.callback(.code("code5678"), authGen: 2)).first,
                       .postSession(companyId: "ctidy", code: "code5678", verifier: "verifier2", next: nil, authGen: 2))
    }

    func testCountsSignedInOnlyWhenThePageSaysSo() {
        var flow = SignInFlow()
        XCTAssertEqual(flow.handle(.start(companyId: "ctidy", prompt: nil)) { "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk" },
                       [.openSheet(companyId: "ctidy", challenge: "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM", prompt: nil, authGen: 1)])
        // one sheet at a time
        XCTAssertEqual(flow.handle(.start(companyId: "chotmic", prompt: nil)), [])
        XCTAssertEqual(flow.handle(.callback(.code("code1234"), authGen: 1)),
                       [.postSession(companyId: "ctidy", code: "code1234", verifier: "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk", next: nil, authGen: 1),
                        .startTimer(authGen: 1, seconds: NativeSignIn.finishTimeout)])
        // a replayed callback never redeems twice
        XCTAssertEqual(flow.handle(.callback(.code("code1234"), authGen: 1)), [])
        // a page reporting signed out, or another company's page, proves nothing
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "ctidy", signedOut: true)), [])
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "chotmic", signedOut: false)), [])
        XCTAssertEqual(flow.handle(.sessionLoaded(authGen: 1)), [.startTimer(authGen: 1, seconds: NativeSignIn.verifyTimeout)])
        XCTAssertEqual(flow.phase, .checking)
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "ctidy", signedOut: false)), [.signedIn(companyId: "ctidy")])
        XCTAssertEqual(flow.phase, .signedIn)
        // a late timer from that attempt changes nothing
        XCTAssertEqual(flow.handle(.timeout(authGen: 1)), [])
    }

    func testGivesTheSessionPostAndThenTheLoadedPageEachTheirOwnWait() {
        XCTAssertEqual(NativeSignIn.verifyTimeout, 35)
        XCTAssertEqual(NativeSignIn.finishTimeout, 45)
        var flow = SignInFlow()
        _ = flow.handle(.start(companyId: "ctidy", prompt: nil))
        // the POST has its own wait while it loads: a slow network never counts against the page
        XCTAssertEqual(flow.handle(.callback(.code("code1234"), authGen: 1)).last, .startTimer(authGen: 1, seconds: NativeSignIn.finishTimeout))
        XCTAssertEqual(flow.phase, .finishing)
        // a load from an older attempt starts nothing
        XCTAssertEqual(flow.handle(.sessionLoaded(authGen: 0)), [])
        XCTAssertEqual(flow.phase, .finishing)
        // once it loaded, the page gets its whole wait from then on, and only once
        XCTAssertEqual(flow.handle(.sessionLoaded(authGen: 1)), [.startTimer(authGen: 1, seconds: NativeSignIn.verifyTimeout)])
        XCTAssertEqual(flow.handle(.sessionLoaded(authGen: 1)), [])
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "ctidy", signedOut: false)), [.signedIn(companyId: "ctidy")])
    }

    func testRevokesASessionWhosePostNeverLoaded() {
        var flow = SignInFlow()
        _ = flow.handle(.start(companyId: "ctidy", prompt: nil))
        _ = flow.handle(.callback(.code("code1234"), authGen: 1))
        // NoStuckSheet: still finishing, the timer ends it; CleanSignedOut: the half-made session is signed out
        XCTAssertEqual(flow.handle(.timeout(authGen: 1)), [.revoke(companyId: "ctidy"), .showError(companyId: "ctidy", .failed)])
        XCTAssertFalse(flow.inFlight)
        // NoFalseSignedIn: a page that reports afterwards proves nothing
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "ctidy", signedOut: false)), [])
        XCTAssertEqual(flow.phase, .failed(.failed))
    }

    func testFailsFastWhenSessionPostFailsAndCancelsRemovedCompanySignIn() {
        var flow = SignInFlow()
        _ = flow.handle(.start(companyId: "ctidy", prompt: nil))
        _ = flow.handle(.callback(.code("code1234"), authGen: 1))
        // Stale gen ignored
        XCTAssertEqual(flow.handle(.sessionFailed(authGen: 0)), [])
        XCTAssertEqual(flow.phase, .finishing)
        // Current gen fails fast without waiting 45s
        XCTAssertEqual(flow.handle(.sessionFailed(authGen: 1)), [.revoke(companyId: "ctidy"), .showError(companyId: "ctidy", .failed)])
        XCTAssertFalse(flow.inFlight)
        _ = flow.handle(.dismissError)

        // Removing a company while its sign-in sheet is up closes the sheet and frees SignInFlow
        _ = flow.handle(.start(companyId: "ctidy", prompt: nil))
        XCTAssertEqual(flow.handle(.cancelCompany("chotmic")), [])
        XCTAssertTrue(flow.inFlight)
        XCTAssertEqual(flow.handle(.cancelCompany("ctidy")), [.closeSheet])
        XCTAssertFalse(flow.inFlight)
        XCTAssertEqual(flow.phase, .idle)
    }

    func testSignsInWhenThePageReportsBeforeItsLoadFinished() {
        var flow = SignInFlow()
        _ = flow.handle(.start(companyId: "ctidy", prompt: nil))
        _ = flow.handle(.callback(.code("code1234"), authGen: 1))
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "ctidy", signedOut: false)), [.signedIn(companyId: "ctidy")])
        // the load finishing afterwards starts no timer for an attempt that is over
        XCTAssertEqual(flow.handle(.sessionLoaded(authGen: 1)), [])
        XCTAssertEqual(flow.handle(.timeout(authGen: 1)), [])
        XCTAssertEqual(flow.phase, .signedIn)
    }

    func testRevokesAnUnconfirmedSessionAfterTheWait() {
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
        XCTAssertEqual(flow.handle(.callback(.error(.notOnRoster, email: "chris@tico.team"), authGen: 7)), [])
        XCTAssertEqual(flow.handle(.callback(.error(.notOnRoster, email: "chris@tico.team"), authGen: 1)),
                       [.showError(companyId: "chotmic", .notOnRoster, email: "chris@tico.team")])
        XCTAssertFalse(flow.inFlight)
        XCTAssertEqual(flow.handle(.start(companyId: "chotmic", prompt: "select_account")).count, 1)
        XCTAssertEqual(flow.handle(.callback(.invalid, authGen: 2)), [.showError(companyId: "chotmic", .failed, email: nil)])
    }

    func testSignsIntoThreeCompaniesAcrossThreeAccountsWithRecovery() {
        var flow = SignInFlow()
        // 1) Tico signs in directly.
        _ = flow.handle(.start(companyId: "ctico", prompt: nil))
        _ = flow.handle(.callback(.code("code-tico-1"), authGen: 1))
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "ctico", signedOut: false)), [.signedIn(companyId: "ctico")])

        // 2) TIDY rejects Tico's account -> recovers with prompt=select_account.
        _ = flow.handle(.start(companyId: "ctidy", prompt: nil))
        XCTAssertEqual(flow.handle(.callback(.error(.notOnRoster, email: "chris@tico.team"), authGen: 2)),
                       [.showError(companyId: "ctidy", .notOnRoster, email: "chris@tico.team")])
        _ = flow.handle(.dismissError)
        XCTAssertEqual(flow.handle(.start(companyId: "ctidy", prompt: "select_account")) { "v-tidy" },
                       [.openSheet(companyId: "ctidy", challenge: PKCE.challenge(for: "v-tidy"), prompt: "select_account", authGen: 3)])
        _ = flow.handle(.callback(.code("code-tidy-1"), authGen: 3))
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "ctidy", signedOut: false)), [.signedIn(companyId: "ctidy")])

        // 3) HotMic signs in via prompt=login fallback.
        XCTAssertEqual(flow.handle(.start(companyId: "chotmic", prompt: "login")) { "v-hotmic" },
                       [.openSheet(companyId: "chotmic", challenge: PKCE.challenge(for: "v-hotmic"), prompt: "login", authGen: 4)])
        _ = flow.handle(.callback(.code("code-hotmic-1"), authGen: 4))
        XCTAssertEqual(flow.handle(.reportSelf(companyId: "chotmic", signedOut: false)), [.signedIn(companyId: "chotmic")])
    }
}

final class CallMachineTests: XCTestCase {
    var tickets = CallTickets()

    func ticket(_ callId: String = "r1", company: String = "ctidy", me: String = "h_maya", attempt: Int = 1) -> CallTicket {
        tickets.reserve(callId: callId, companyId: company, me: me, attempt: attempt)
    }

    func testRunsACallFromJoinToReady() {
        var call = CallMachine()
        XCTAssertEqual(call.webPhase, "idle")
        let first = ticket()
        XCTAssertTrue(call.handle(.join(first, muted: true)))
        XCTAssertEqual(call.webPhase, "joining")
        XCTAssertFalse(call.handle(.join(ticket("r2", company: "chotmic"), muted: false)))
        call.handle(.audioActivated)
        call.handle(.connected(at: 100, identity: "h_maya"))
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
        XCTAssertNil(call.ticket)
    }

    func testNeverGoesLiveAsAnyoneButTheActorThePageJoinedFor() {
        var call = CallMachine()
        call.handle(.join(ticket(me: "h_maya"), muted: false))
        call.handle(.connected(at: 1, identity: "h_someone_else"))
        XCTAssertEqual(call.phase, .ending)
        XCTAssertEqual(call.endReason, .identityMismatch)
        XCTAssertNil(call.startedAt)
        var unnamed = CallMachine()
        unnamed.handle(.join(ticket(), muted: false))
        unnamed.handle(.connected(at: 1, identity: nil))
        XCTAssertNotEqual(unnamed.phase, .active)
    }

    func testReservesEachJoinSoACancelledOneNeverAdvancesAnother() {
        // Company A's join is reserved, then Company B's replaces it before A's permission answer comes back.
        let a = ticket("ra", company: "cacme", attempt: 5)
        let b = ticket("rb", company: "cbeta", attempt: 5)
        XCTAssertFalse(tickets.isCurrent(a))
        XCTAssertTrue(tickets.isCurrent(b))
        XCTAssertNotEqual(a.uuid, b.uuid)
        // the page may repeat an attempt number: the app's own serial still tells them apart
        let again = ticket("rb", company: "cbeta", attempt: 5)
        XCTAssertNotEqual(again, b)
        XCTAssertFalse(tickets.isCurrent(b))
        // a leave or removal of another company leaves the reservation; its own company's cancels it
        tickets.cancel(companyId: "cacme")
        XCTAssertTrue(tickets.isCurrent(again))
        tickets.cancel(companyId: "cbeta")
        XCTAssertNil(tickets.current)
        XCTAssertFalse(tickets.isCurrent(nil))
    }

    func testTellsThePageEveryEndAsPR1sSessionReadsIt() {
        // session.ts onNative: byServer only when the room closed for everyone; the server's own reasons are named;
        // anything else is a drop that leaves me listed until the page leaves.
        XCTAssertEqual(CallEndReason.fromLiveKit(errorCode: 503), .roomDeleted)
        XCTAssertTrue(CallEndReason.roomDeleted.ended == ("room-deleted", true))
        XCTAssertTrue(CallEndReason.fromLiveKit(errorCode: 500).ended == ("duplicate-identity", false))
        XCTAssertTrue(CallEndReason.fromLiveKit(errorCode: 502).ended == ("removed", false))
        XCTAssertTrue(CallEndReason.fromLiveKit(errorCode: 501).ended == ("server-shutdown", false))
        // no reason, the signal, a timeout, the media, a state mismatch, a failed join: dropped
        for code in [nil, 0, 101, 201, 504, 505, 601] as [Int?] {
            XCTAssertTrue(CallEndReason.fromLiveKit(errorCode: code).ended == ("dropped", false), "\(String(describing: code))")
        }
        for local in [CallEndReason.lost, .timeout, .identityMismatch, .callKitRefused] {
            XCTAssertTrue(local.ended == ("dropped", false), local.rawValue)
        }
        XCTAssertTrue(CallEndReason.left.ended == ("left", false))
        XCTAssertTrue(CallEndReason.replaced.ended == ("replaced", false))
        for reason in [CallEndReason.left, .duplicateIdentity, .removed, .serverShutdown, .lost, .micRefused, .noMic, .timeout, .replaced,
                       .identityMismatch, .callKitRefused]
        {
            XCTAssertFalse(reason.byServer, reason.rawValue)
        }
        // the microphone's own failures are the page's mic phases
        XCTAssertEqual(CallEndReason.microphone(errorCode: 705), .micRefused)
        XCTAssertEqual(CallEndReason.microphone(errorCode: 701), .noMic)
        XCTAssertNil(CallEndReason.microphone(errorCode: 201))
        XCTAssertEqual(CallEndReason.micRefused.webPhase, "mic-refused")
        XCTAssertEqual(CallEndReason.noMic.webPhase, "no-mic")
    }

    func testEndsForGoodWhenTheSamePersonJoinsFromTheDesktop() {
        var call = CallMachine()
        call.handle(.join(ticket(), muted: false))
        call.handle(.connected(at: 1, identity: "h_maya"))
        call.handle(.ended(.fromLiveKit(errorCode: 500)))
        XCTAssertEqual(call.endReason, .duplicateIdentity)
        XCTAssertFalse(call.handle(.reconnected))
        XCTAssertFalse(call.handle(.networkDropped))
        XCTAssertEqual(call.phase, .ending)
        XCTAssertEqual(CallEndReason.lost.webPhase, "lost")
    }

    func testNamesTheCallAndAttemptOnEveryPatch() {
        var call = CallMachine()
        let t = ticket("r9", me: "h_maya", attempt: 1_764_000_000_001)
        call.handle(.join(t, muted: false))
        call.handle(.connected(at: 2, identity: "h_maya"))
        let people = CallPeople.split([(identity: "h_ben", microphoneOn: false)])
        let state = CallPatch.state(call, people: people, speaking: ["h_ben"], caption: nil, screen: nil)
        XCTAssertEqual(state["callId"] as? String, "r9")
        XCTAssertEqual(state["attempt"] as? Int, 1_764_000_000_001)
        XCTAssertEqual(state["me"] as? String, "h_maya")
        XCTAssertEqual(state["phase"] as? String, "live")
        XCTAssertEqual(state["startedAt"] as? Double, 2000)
        // only NativeCallState's fields, and the two that name the call
        XCTAssertEqual(Set(state.keys), ["callId", "attempt", "phase", "muted", "me", "others", "voice", "speaking", "mutedIds", "caption",
                                         "startedAt", "screen"])
        let levels = CallPatch.levels(["h_ben": 0.5], for: t)
        XCTAssertEqual(levels["callId"] as? String, "r9")
        XCTAssertEqual(levels["attempt"] as? Int, 1_764_000_000_001)
        XCTAssertEqual(Set(levels.keys), ["callId", "attempt", "levels"])
        let ended = CallPatch.ended(.duplicateIdentity, for: t)
        XCTAssertEqual(ended["attempt"] as? Int, 1_764_000_000_001)
        XCTAssertEqual(ended["ended"] as? [String: AnyHashable], ["reason": "duplicate-identity", "byServer": false])
        let current = CallPatch.current(t, state: state)
        XCTAssertEqual(current["callId"] as? String, "r9")
        XCTAssertEqual(current["attempt"] as? Int, 1_764_000_000_001)
        XCTAssertEqual(current["me"] as? String, "h_maya")
        XCTAssertNotNil(current["state"] as? [String: Any])
    }

    func testPutsTicosRecorderInTheVoiceNotAmongTheOthers() {
        let people = CallPeople.split([(identity: "h_ben", microphoneOn: true), (identity: "tico-recorder-r1", microphoneOn: false),
                                       (identity: "h_ana", microphoneOn: false)])
        XCTAssertEqual(people, CallPeople(others: ["h_ben", "h_ana"], voice: "tico-recorder-r1", mutedIds: ["h_ana"]))
        XCTAssertNil(CallPeople.split([(identity: "h_ben", microphoneOn: true)]).voice)
    }

    func testTimesOutOnlyWhileConnectingAndKeepsCallsOffTheReadyPhase() {
        var call = CallMachine()
        XCTAssertFalse(call.handle(.connectTimeout))
        XCTAssertFalse(call.handle(.audioActivated))
        call.handle(.pageAttached(true))
        XCTAssertFalse(call.pageAttached)
        call.handle(.refused(.noMic))
        XCTAssertEqual(call.webPhase, "no-mic")
        call.handle(.refused(.micRefused))
        XCTAssertEqual(call.webPhase, "mic-refused")
        XCTAssertFalse(call.handle(.refused(.lost)))
        call.handle(.join(ticket(), muted: false))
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
