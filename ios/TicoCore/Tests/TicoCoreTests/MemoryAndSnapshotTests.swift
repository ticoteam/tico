import TicoCore
import XCTest

/// desktop/src/main/memory.test.ts, with the phone's limit of three.
final class MemoryPoolTests: XCTestCase {
    func view(_ id: String, _ shownAt: Double, loaded: Bool = true, inCall: Bool = false) -> MemoryPool.ViewUse {
        .init(id: id, loaded: loaded, shownAt: shownAt, inCall: inCall)
    }

    func testKeepsThreePagesWarmByDefault() {
        XCTAssertEqual(MAX_LIVE, 3)
        XCTAssertEqual(viewsToUnload([view("a", 1), view("b", 2), view("c", 3)], activeId: "a"), [])
        XCTAssertEqual(viewsToUnload([view("a", 1), view("b", 2), view("c", 3), view("d", 4)], activeId: "d"), ["a"])
    }

    func testKeepsEveryPageLoadedUpToTheLimit() {
        XCTAssertEqual(viewsToUnload([view("a", 1), view("b", 2), view("c", 3)], activeId: "a", max: 3), [])
        XCTAssertEqual(viewsToUnload([view("a", 1), view("b", 2), view("c", 3), view("d", 4, loaded: false)], activeId: "a", max: 3), [])
    }

    func testUnloadsTheOneShownLongestAgoNeverTheOneOnScreenOrOneInACall() {
        let views = [view("a", 1), view("b", 2, inCall: true), view("c", 3), view("d", 4)]
        XCTAssertEqual(viewsToUnload(views, activeId: "a", max: 3), ["c"])
        XCTAssertEqual(viewsToUnload(views, activeId: "a", max: 2), ["c", "d"])
        XCTAssertEqual(viewsToUnload([view("a", 1), view("b", 2, inCall: true)], activeId: "a", max: 1), [])
    }

    func testReloadsAPageWhoseContentEndedOnceButNotOneThatKeepsEnding() {
        var crashes = CrashLoop()
        XCTAssertTrue(crashes.crashed(at: 100))
        XCTAssertFalse(crashes.crashed(at: 130))
        // a minute later the earlier ends are forgotten
        XCTAssertTrue(crashes.crashed(at: 200))
        XCTAssertFalse(crashes.crashed(at: 259))
        XCTAssertFalse(crashes.crashed(at: 300))
        XCTAssertTrue(crashes.crashed(at: 400))
    }

    func testAsksTheServersAtLaunchAndAtMostOnceAMinuteFromTheForeground() {
        var gate = HealthRefreshGate()
        XCTAssertTrue(gate.allow(at: 1000, force: true))
        XCTAssertFalse(gate.allow(at: 1001))
        XCTAssertFalse(gate.allow(at: 1059))
        XCTAssertTrue(gate.allow(at: 1060))
        XCTAssertFalse(gate.allow(at: 1061))
        // a launch always asks
        XCTAssertTrue(gate.allow(at: 1062, force: true))
        XCTAssertFalse(gate.allow(at: 1100))
    }

    func testUnderMemoryPressureKeepsOnlyThePageOnScreenTheCallsToo() {
        let views = [view("a", 3), view("b", 1, inCall: true), view("c", 2), view("d", 4, loaded: false)]
        XCTAssertEqual(MemoryPool.viewsToUnloadUnderPressure(views, activeId: "a"), ["b", "c"])
    }

    func testLoadsTheActiveCompanyFirstAtStartThenTheOthersInOrder() {
        XCTAssertEqual(MemoryPool.loadAtStart(["a", "b", "c", "d"], activeId: "c", max: 2), ["c", "a"])
        XCTAssertEqual(MemoryPool.loadAtStart(["a", "b"], activeId: nil, max: 6), ["a", "b"])
        XCTAssertEqual(MemoryPool.loadAtStart(["a", "b"], activeId: "gone", max: 1), ["a"])
    }
}

/// The App Group file the widgets and App Intents read.
final class AppGroupSnapshotTests: XCTestCase {
    let model = CompanyStoreModel(active: "ctidy", companies: [
        Company(id: "ctidy", origin: "https://tidy.tico.team", storeUUID: UUID(), name: "TIDY", email: "dana@tidy.example", signedOut: false),
        Company(id: "chotmic", origin: "https://hotmic.tico.team", storeUUID: UUID(), name: "hotMic", email: "dana@personal.example", signedOut: true),
        Company(id: "cnew", origin: "https://secret-host.example", storeUUID: UUID(), name: "", email: ""),
    ])

    func testHoldsNamesInitialsSignedOutAndOrderOnly() {
        let entries = AppGroupSnapshot.entries(from: model)
        XCTAssertEqual(entries, [
            SnapshotEntry(id: "ctidy", name: "TIDY", initial: "T", signedOut: false, order: 0),
            SnapshotEntry(id: "chotmic", name: "hotMic", initial: "H", signedOut: true, order: 1),
            SnapshotEntry(id: "cnew", name: "Company", initial: "C", signedOut: true, order: 2),
        ])
        let json = String(decoding: AppGroupSnapshot.encode(entries), as: UTF8.self)
        for secret in ["tico.team", "secret-host", "https", "@", "dana", "origin", "email", "storeUUID", "needs", "lastUrl", "token", "cookie"] {
            XCTAssertFalse(json.contains(secret), secret)
        }
        let keys = (try! JSONSerialization.jsonObject(with: Data(json.utf8)) as! [[String: Any]]).flatMap(\.keys)
        XCTAssertEqual(Set(keys), ["id", "name", "initial", "signedOut", "order"])
    }

    func testWritesAtomicallyAndReadsBackInOrder() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("snapshot-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: dir) }
        let entries = AppGroupSnapshot.entries(from: model)
        try AppGroupSnapshot.write(entries, to: dir)
        XCTAssertEqual(AppGroupSnapshot.read(from: dir), entries)
        // a removed company leaves the snapshot
        try AppGroupSnapshot.write(AppGroupSnapshot.entries(from: model.removing("chotmic")), to: dir)
        XCTAssertEqual(AppGroupSnapshot.read(from: dir).map(\.id), ["ctidy", "cnew"])
        let leftovers = try FileManager.default.contentsOfDirectory(atPath: dir.path)
        XCTAssertEqual(leftovers, [AppGroupSnapshot.fileName])
    }

    func testReadsAnythingElseAsNoCompaniesAndDropsBadIds() {
        XCTAssertEqual(AppGroupSnapshot.decode(Data("{".utf8)), [])
        XCTAssertEqual(AppGroupSnapshot.read(from: URL(fileURLWithPath: "/nonexistent-\(UUID().uuidString)")), [])
        let raw = Data(#"[{"id":"../x","name":"X","initial":"X","signedOut":false,"order":0},{"id":"cb","name":"B","initial":"B","signedOut":true,"order":2},{"id":"ca","name":"A","initial":"A","signedOut":false,"order":1},{"id":"ca","name":"A2","initial":"A","signedOut":false,"order":3}]"#.utf8)
        XCTAssertEqual(AppGroupSnapshot.decode(raw).map(\.id), ["ca", "cb"])
    }

    func testRedactsANameThatGivesAwayTheHostOriginOrEmail() {
        let leaky = CompanyStoreModel(active: "c1", companies: [
            Company(id: "c1", origin: "https://tidy.tico.team", storeUUID: UUID(), name: "TIDY.tico.team"),
            Company(id: "c2", origin: "https://hotmic.tico.team", storeUUID: UUID(), name: "dana@hotmic.example", email: "dana@hotmic.example"),
            Company(id: "c3", origin: "https://acme.tico.team", storeUUID: UUID(), name: "Acme", email: "dana@acme.example"),
        ])
        let entries = AppGroupSnapshot.entries(from: leaky)
        XCTAssertEqual(entries.map(\.name), ["Company", "Company", "Acme"])
        XCTAssertEqual(entries.map(\.initial), ["C", "C", "A"])
        // the same rule as another company's page is given
        XCTAssertEqual(entries.map(\.name), leaky.companyRefs(for: nil) { _ in (signedOut: true, needs: 0) }.map(\.name))
    }

    func testTakesTheFirstLetterOrDigitAsTheInitial() {
        XCTAssertEqual(AppGroupSnapshot.initial(of: "acme"), "A")
        XCTAssertEqual(AppGroupSnapshot.initial(of: "  (9th)"), "9")
        XCTAssertEqual(AppGroupSnapshot.initial(of: "Ölwerk"), "Ö")
        XCTAssertEqual(AppGroupSnapshot.initial(of: "—"), "C")
    }
}
