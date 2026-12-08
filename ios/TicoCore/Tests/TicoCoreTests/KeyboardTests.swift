import TicoCore
import XCTest

/// The grey bar over the keyboard (previous, next, Done) is gone from the web view, so a drag down on the page is
/// how the keyboard closes.
final class KeyboardTests: XCTestCase {
    func testFindsWebKitsContentViewTheBarHangsOn() {
        XCTAssertTrue(KeyboardBar.isContentView("WKContentView"))
        XCTAssertFalse(KeyboardBar.isContentView("WKScrollView"))
        XCTAssertFalse(KeyboardBar.isContentView("UIView"))
    }

    func testDoesNotWrapAContentViewTwice() {
        XCTAssertEqual(KeyboardBar.barless("WKContentView"), "WKContentView_TicoNoBar")
        XCTAssertNil(KeyboardBar.barless("WKContentView_TicoNoBar"))
    }

    func testADragDownClosesTheKeyboard() {
        XCTAssertTrue(KeyboardBar.closes(dx: 0, dy: 40))
        XCTAssertTrue(KeyboardBar.closes(dx: -15, dy: 90))
        XCTAssertTrue(KeyboardBar.closes(dx: 30, dy: 50))
    }

    func testAShortSidewaysOrUpwardDragLeavesTheKeyboardUp() {
        XCTAssertFalse(KeyboardBar.closes(dx: 0, dy: 39))
        XCTAssertFalse(KeyboardBar.closes(dx: 60, dy: 50))
        XCTAssertFalse(KeyboardBar.closes(dx: -45, dy: 45))
        XCTAssertFalse(KeyboardBar.closes(dx: 0, dy: -80))
    }

    func testKeepsTheBarOnAPageThatCannotCloseTheKeyboardItself() {
        // the web view's answer to probeScript: a page from before closeKeyboard answers false, a blank one nothing
        XCTAssertTrue(KeyboardBar.pageCloses(true))
        XCTAssertTrue(KeyboardBar.pageCloses(NSNumber(value: true)))
        XCTAssertFalse(KeyboardBar.pageCloses(false))
        XCTAssertFalse(KeyboardBar.pageCloses(nil))
        XCTAssertFalse(KeyboardBar.pageCloses("true"))
    }
}
