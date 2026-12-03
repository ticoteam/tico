import TicoCore
import XCTest

/// desktop/src/main/companies.test.ts (companies.json, bridge arguments, companyRefs).
final class CompaniesTests: XCTestCase {
    let u1 = UUID(uuidString: "9F2C0000-0000-4000-8000-000000000001")!
    let u2 = UUID(uuidString: "41AB0000-0000-4000-8000-000000000002")!
    let u3 = UUID(uuidString: "C7D00000-0000-4000-8000-000000000003")!

    func testDropsBadEntriesAndRepeatedOriginsAndKeepsAValidActiveOne() {
        let file = CompanyStoreModel.parse(json: [
            "version": 1,
            "active": "cmissing",
            "companies": [
                ["id": "cacme", "origin": "https://acme.tico.team", "storeUUID": u1.uuidString, "name": "Acme", "email": "a@acme.example",
                 "lastUrl": "https://acme.tico.team/flow", "signedOut": false],
                ["id": "cdup", "origin": "https://acme.tico.team", "storeUUID": u2.uuidString],
                ["id": "BAD ID", "origin": "https://beta.tico.team", "storeUUID": u2.uuidString],
                ["id": "chttp", "origin": "http://tico.example.com", "storeUUID": u2.uuidString],
                ["id": "cpath", "origin": "https://beta.tico.team/", "storeUUID": u2.uuidString],
                ["id": "cnostore", "origin": "https://delta.tico.team"],
                ["id": "csamestore", "origin": "https://epsilon.tico.team", "storeUUID": u1.uuidString],
                ["id": "clast", "origin": "https://gamma.tico.team", "storeUUID": u3.uuidString, "lastUrl": "https://evil.example/"],
            ],
        ] as [String: Any], policy: .release)
        XCTAssertEqual(file.companies.map(\.id), ["cacme", "clast"])
        XCTAssertEqual(file.active, "cacme")
        XCTAssertEqual(file.companies[0].storeUUID, u1)
        XCTAssertEqual(file.companies[0].lastUrl, "https://acme.tico.team/flow")
        XCTAssertFalse(file.companies[0].signedOut)
        XCTAssertNil(file.companies[1].lastUrl)
        XCTAssertTrue(file.companies[1].signedOut)
        XCTAssertEqual(CompanyStoreModel.parse(json: ["version": 2, "companies": [Any]()]), .empty)
        XCTAssertEqual(CompanyStoreModel.parse(Data("not json".utf8)), .empty)
    }

    func testALoopbackServerIsKeptOnlyInADebugBuild() {
        let json: [String: Any] = ["version": 1, "companies": [["id": "clocal", "origin": "http://127.0.0.1:8765", "storeUUID": u1.uuidString]]]
        XCTAssertEqual(CompanyStoreModel.parse(json: json, policy: .debug).companies.map(\.id), ["clocal"])
        XCTAssertEqual(CompanyStoreModel.parse(json: json, policy: .release).companies, [])
    }

    func testRoundTripsThroughItsFile() throws {
        var (model, _, _) = try CompanyStoreModel.empty.adding(origin: "https://acme.tico.team", id: "c1", storeUUID: u1)
        model = model.reportingSelf("c1", name: "Acme", email: "m@acme.example", signedOut: false).settingLastUrl("c1", "https://acme.tico.team/tasks")
        XCTAssertEqual(CompanyStoreModel.parse(model.encoded(), policy: .release), model)
    }

    func testAddsFindsSwitchesAndRemoves() throws {
        let first = try CompanyStoreModel.empty.adding(origin: "https://acme.tico.team", id: "c1", storeUUID: u1)
        XCTAssertFalse(first.existed)
        var file = try first.model.adding(origin: "https://beta.tico.team", id: "c2", storeUUID: u2).model
        XCTAssertEqual(file.active, "c2")
        let again = try file.adding(origin: "https://acme.tico.team", id: "c3", storeUUID: u3)
        XCTAssertTrue(again.existed)
        XCTAssertEqual(again.company.id, "c1")
        XCTAssertEqual(again.model.active, "c1")
        file = file.settingLastUrl("c1", "https://beta.tico.team/")
        XCTAssertNil(file.companies[0].lastUrl)
        file = file.settingLastUrl("c1", "https://acme.tico.team/api/v2/logout")
        XCTAssertNil(file.companies[0].lastUrl)
        file = file.removing("c2")
        XCTAssertEqual(file.active, "c1")
        XCTAssertEqual(file.companies.map(\.id), ["c1"])
        XCTAssertThrowsError(try file.adding(origin: "https://x.tico.team", id: "../x", storeUUID: u3))
        // a store is never shared: a second company cannot reuse one
        XCTAssertThrowsError(try file.adding(origin: "https://x.tico.team", id: "c9", storeUUID: u1))
        XCTAssertEqual(file.activating("cgone"), file)
    }

    func testMakesIdsThatPassItsOwnCheck() {
        XCTAssertEqual(Companies.newId(hex: "0A1B2C3D4E5F60718293"), "c0a1b2c3d4e5f6071")
        XCTAssertTrue(Companies.isValidId(Companies.randomId()))
    }

    func testTellsAPageAboutTheOtherCompaniesOnlyWhatTheSwitcherDraws() {
        let origin = "https://acme.tico.team"
        let file = CompanyStoreModel(active: "cbeta", companies: [
            Company(id: "cacme", origin: origin, storeUUID: u1, name: "Acme", email: "m@acme.example"),
            Company(id: "cbeta", origin: "https://beta.tico.team", storeUUID: u2, name: "", email: "m@beta.example"),
        ])
        let refs = companyRefs(file, forId: "cacme") { id in (signedOut: id == "cbeta", needs: id == "cbeta" ? 3 : 1) }
        XCTAssertEqual(refs, [
            CompanyRef(id: "cacme", origin: origin, name: "Acme", email: "m@acme.example", active: false, isSelf: true, signedOut: false, needs: 1),
            // never the host: an unnamed company is "Company"
            CompanyRef(id: "cbeta", origin: "", name: "Company", email: "", active: true, isSelf: false, signedOut: true, needs: 3),
        ])
        // nor in a name that holds it: the host, the origin or the account's email, in any case
        let named = CompanyStoreModel(active: "cacme", companies: [
            Company(id: "cacme", origin: origin, storeUUID: u1, name: "acme.tico.team", email: "m@acme.example"),
            Company(id: "c1", origin: "https://one.tico.team:8443", storeUUID: u2, name: "One.Tico.Team:8443 hub"),
            Company(id: "c2", origin: "https://two.tico.team", storeUUID: u3, name: "Two (HTTPS://two.tico.team)"),
            Company(id: "c3", origin: "https://three.tico.team", storeUUID: UUID(), name: "Dana@Three.example", email: "dana@three.example"),
            Company(id: "c4", origin: "https://four.tico.team", storeUUID: UUID(), name: "Four", email: "dana@four.example"),
        ])
        let names = companyRefs(named, forId: "cacme") { _ in (signedOut: false, needs: 0) }.map(\.name)
        // its own page sees its own name as it is
        XCTAssertEqual(names, ["acme.tico.team", "Company", "Company", "Company", "Four"])
        let json = String(decoding: try! JSONEncoder().encode(refs[1]), as: UTF8.self)
        XCTAssertTrue(json.contains("\"self\":false"))
        XCTAssertFalse(json.contains("beta.tico.team"))
        XCTAssertFalse(json.contains("@"))
    }

    func testListsTheMostRecentlyShownFirst() {
        let file = CompanyStoreModel(active: "a", companies: [
            Company(id: "a", origin: "https://a.example", storeUUID: u1, lastShownAt: 10),
            Company(id: "b", origin: "https://b.example", storeUUID: u2, lastShownAt: 30),
            Company(id: "c", origin: "https://c.example", storeUUID: u3, lastShownAt: 20),
        ])
        XCTAssertEqual(file.recent(limit: 2).map(\.id), ["b", "c"])
        XCTAssertEqual(file.markingShown("a", at: 40).recent(limit: 3).map(\.id), ["a", "b", "c"])
    }
}

/// desktop/src/main/validate.ts's checks, as the bridge handler runs them.
final class BridgeArgsTests: XCTestCase {
    let origin = "https://acme.tico.team"

    func testAcceptsOnlyTheShapesTheBridgePromises() throws {
        XCTAssertEqual(try BridgeArgs.companyId("c0a1b2"), "c0a1b2")
        XCTAssertEqual(try BridgeArgs.callId("0b8f7a52-1c3e-4c1a-9d1e-2f3a4b5c6d7e"), "0b8f7a52-1c3e-4c1a-9d1e-2f3a4b5c6d7e")
        XCTAssertEqual(try BridgeArgs.count(12), 12)
        XCTAssertEqual(try BridgeArgs.urlOnOrigin("https://acme.tico.team/threads/1", origin: origin), "https://acme.tico.team/threads/1")
        XCTAssertEqual(try BridgeArgs.selfInfo(["name": "Maya", "email": "m@acme.example", "signedOut": false]),
                       SelfInfo(name: "Maya", email: "m@acme.example", signedOut: false))
        XCTAssertEqual(try BridgeArgs.filesOrigin("https://files.acme.example", companyOrigin: origin), "https://files.acme.example")
        XCTAssertNil(try BridgeArgs.serverPrefill("ftp://x"))
        let join = try BridgeArgs.callJoin(["callId": "r1", "url": "wss://lk.acme.example", "token": "a.b-c_d", "title": "Weekly ops", "muted": true,
                                            "me": "h_maya", "attempt": 1_764_000_000_123])
        XCTAssertEqual(join, CallJoin(callId: "r1", url: "wss://lk.acme.example", token: "a.b-c_d", title: "Weekly ops", muted: true,
                                      me: "h_maya", attempt: 1_764_000_000_123))
    }

    func testTakesExactlyTheHapticKindsThePageSends() throws {
        // web/src/desktop HapticKind
        for kind in ["light", "medium", "selection", "success", "error"] {
            XCTAssertEqual(try BridgeArgs.haptic(kind).rawValue, kind)
        }
        for bad: Any in ["send", "mute", "switch", "heavy", "", 1, NSNull()] {
            XCTAssertThrowsError(try BridgeArgs.haptic(bad), "\(bad)")
        }
    }

    func testRefusesAJoinWithoutTheActorAndAttemptItIsFor() {
        let base: [String: Any] = ["callId": "r1", "url": "wss://lk.acme.example", "token": "a.b-c_d", "title": "", "muted": false, "me": "h_maya", "attempt": 7]
        XCTAssertNoThrow(try BridgeArgs.callJoin(base))
        var bad: [[String: Any]] = []
        for (key, value) in [("me", nil), ("me", ""), ("me", 3), ("me", "a\u{0}b"), ("me", String(repeating: "x", count: 201)),
                             ("attempt", nil), ("attempt", "7"), ("attempt", 1.5), ("attempt", -1), ("attempt", true)] as [(String, Any?)]
        {
            var o = base
            o[key] = value
            bad.append(o)
        }
        for o in bad { XCTAssertThrowsError(try BridgeArgs.callJoin(o), "\(o)") }
    }

    func testThrowsOnAnythingElse() {
        let bad: [() throws -> Any?] = [
            { try BridgeArgs.companyId("../etc") },
            { try BridgeArgs.companyId([String: Any]()) },
            { try BridgeArgs.callId("a/b") },
            { try BridgeArgs.count(-1) },
            { try BridgeArgs.count(1.5) },
            { try BridgeArgs.count("3") },
            { try BridgeArgs.count(100_000) },
            { try BridgeArgs.count(true) },
            { try BridgeArgs.urlOnOrigin("https://evil.example/", origin: self.origin) },
            { try BridgeArgs.urlOnOrigin("javascript:alert(1)", origin: self.origin) },
            { try BridgeArgs.selfInfo(["name": "x", "email": "y", "signedOut": false, "extra": 1]) },
            { try BridgeArgs.selfInfo(["name": String(repeating: "x", count: 201), "email": "", "signedOut": false]) },
            { try BridgeArgs.selfInfo(["name": "x", "email": "y", "signedOut": 0]) },
            { try BridgeArgs.filesOrigin(self.origin, companyOrigin: self.origin) },
            { try BridgeArgs.filesOrigin("http://files.example", companyOrigin: self.origin) },
            { try BridgeArgs.filesOrigin("https://files.example/path", companyOrigin: self.origin) },
            // the same host on another port shares the company's cookies: refused
            { try BridgeArgs.filesOrigin("https://acme.tico.team:8443", companyOrigin: self.origin) },
            { try BridgeArgs.bool("true") },
            { try BridgeArgs.bool(1) },
            { try BridgeArgs.haptic("buzz") },
            { try BridgeArgs.callJoin(["callId": "r1", "url": "http://lk.example", "token": "t", "me": "h_maya", "attempt": 1]) },
            { try BridgeArgs.callJoin(["callId": "r1", "url": "wss://lk.example", "token": "t\"x", "me": "h_maya", "attempt": 1]) },
            { try BridgeArgs.callJoin(["callId": "r/1", "url": "wss://lk.example", "token": "t", "me": "h_maya", "attempt": 1]) },
            { try BridgeArgs.callJoin(["callId": "r1", "url": "wss://lk.example", "token": "t", "me": "h_maya", "attempt": 1, "extra": 1]) },
        ]
        for (i, f) in bad.enumerated() {
            XCTAssertThrowsError(try f(), "case \(i)") { XCTAssertTrue($0 is BadArgument, "case \(i)") }
        }
    }

    func testTakesAPageToSwitchToOnlyFromTheCompanyItselfAndOnlyAnAppPage() throws {
        let beta = "https://beta.tico.team"
        XCTAssertNil(try BridgeArgs.switchURL("\(beta)/api/v2/logout", callerId: "cacme", targetId: "cbeta", origin: beta))
        XCTAssertNil(try BridgeArgs.switchURL("\(beta)/next/flow", callerId: "cacme", targetId: "cbeta", origin: beta))
        XCTAssertEqual(try BridgeArgs.switchURL("\(origin)/next/task/412", callerId: "cacme", targetId: "cacme", origin: origin), "\(origin)/next/task/412")
        XCTAssertNil(try BridgeArgs.switchURL(nil, callerId: "cacme", targetId: "cacme", origin: origin))
        for path in ["/api/v2/logout", "/auth/login", "/auth", "/%61pi/v2/logout", "//auth/login", "/next/..%2fapi/v2/logout", "/x/../api/v2/logout", "/call/r1?window=1"] {
            XCTAssertThrowsError(try BridgeArgs.switchURL("\(origin)\(path)", callerId: "cacme", targetId: "cacme", origin: origin), path)
        }
        XCTAssertThrowsError(try BridgeArgs.switchURL("\(beta)/next/", callerId: "cacme", targetId: "cacme", origin: origin))
    }

    func testSendsToAViewOnlyWhileItShowsItsOwnCompany() {
        XCTAssertTrue(BridgeArgs.onOwnOrigin("https://acme.tico.team/", origin: origin))
        XCTAssertFalse(BridgeArgs.onOwnOrigin("https://accounts.google.com/o/oauth2/auth", origin: origin))
        XCTAssertFalse(BridgeArgs.onOwnOrigin("https://team.cloudflareaccess.com/cdn-cgi/access/login/acme.tico.team", origin: origin))
        XCTAssertFalse(BridgeArgs.onOwnOrigin("about:blank", origin: origin))
        XCTAssertFalse(BridgeArgs.onOwnOrigin("", origin: origin))
        XCTAssertFalse(BridgeArgs.onOwnOrigin(nil, origin: origin))
    }

    func testLetsOnlyTheMainFrameOnTheCanonicalSchemeHostAndPortCall() {
        XCTAssertTrue(BridgeArgs.senderAllowed(scheme: "https", host: "acme.tico.team", port: 0, isMainFrame: true, origin: origin))
        XCTAssertTrue(BridgeArgs.senderAllowed(scheme: "https", host: "ACME.tico.team", port: 443, isMainFrame: true, origin: origin))
        XCTAssertFalse(BridgeArgs.senderAllowed(scheme: "https", host: "acme.tico.team", port: 0, isMainFrame: false, origin: origin))
        XCTAssertFalse(BridgeArgs.senderAllowed(scheme: "https", host: "acme.tico.team", port: 8443, isMainFrame: true, origin: origin))
        XCTAssertFalse(BridgeArgs.senderAllowed(scheme: "http", host: "acme.tico.team", port: 0, isMainFrame: true, origin: origin))
        XCTAssertFalse(BridgeArgs.senderAllowed(scheme: "https", host: "files.acme.example", port: 0, isMainFrame: true, origin: origin))
        XCTAssertFalse(BridgeArgs.senderAllowed(scheme: "https", host: "acme.tico.team.evil.example", port: 0, isMainFrame: true, origin: origin))
        XCTAssertFalse(BridgeArgs.senderAllowed(scheme: nil, host: nil, port: 0, isMainFrame: true, origin: origin))
        XCTAssertTrue(BridgeArgs.senderAllowed(scheme: "http", host: "::1", port: 8765, isMainFrame: true, origin: "http://[::1]:8765"))
    }
}
