import Foundation

// The grey bar iOS puts over the keyboard for a web page's field (previous, next and a Done tick). WebKit has no
// setting for it: the field's first responder is WebKit's content view, so the app gives that view a subclass whose
// `inputAccessoryView` is nil (CompanyWebView.swift). With Done gone, a drag down on the page closes the keyboard.
// Pure: the web view applies these.

public enum KeyboardBar {
    /// The suffix of the subclass that has no bar.
    public static let suffix = "_TicoNoBar"
    /// How far down (points) a drag goes before the keyboard closes.
    public static let closeDistance = 40.0

    /// WebKit's content view (a private class, `WKContentView` today): the view the bar hangs on.
    public static func isContentView(_ className: String) -> Bool {
        className.hasPrefix("WKContent")
    }

    /// The name of the barless subclass of `className`, or nil when the view already is one.
    public static func barless(_ className: String) -> String? {
        className.hasSuffix(suffix) ? nil : className + suffix
    }

    /// A drag by (dx, dy) points closes the keyboard: far enough down, and more down than sideways. Upward drags
    /// (reading back up a list) leave it open, as in Messages.
    public static func closes(dx: Double, dy: Double) -> Bool {
        dy >= closeDistance && dy > abs(dx)
    }

    /// Asks the page to close the keyboard (web/src/lib/keyboard.ts closeKeyboard): the field loses focus without the
    /// page being told, so a field that saves on blur keeps its draft. A server whose page has no such function is
    /// left alone, rather than blurring a field that would save.
    public static let closeScript = "window.__ticoCloseKeyboard && window.__ticoCloseKeyboard(); 0"
}
