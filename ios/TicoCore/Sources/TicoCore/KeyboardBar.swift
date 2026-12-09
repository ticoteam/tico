import Foundation

// The grey bar iOS puts over the keyboard for a web page's field (previous, next and a Done tick). WebKit has no
// setting for it: the field's first responder is WebKit's content view, so the app swizzles `inputAccessoryView` once
// on that class (CompanyWebView.swift) to return nil for a web view whose page can close the keyboard itself, while
// calling the original implementation everywhere else. With Done gone, a drag down on the page closes the keyboard.
// Pure: the web view applies these.

public enum KeyboardBar {
    /// How far down (points) a drag goes before the keyboard closes.
    public static let closeDistance = 40.0

    /// WebKit's content view (a private class, `WKContentView` today): the view the bar hangs on.
    public static func isContentView(_ className: String) -> Bool {
        className.hasPrefix("WKContent")
    }

    /// True when a runtime class is a KVO dynamic subclass that must never be swizzled directly.
    public static func isKVOSubclass(_ className: String) -> Bool {
        className.hasPrefix("NSKVONotifying_")
    }

    /// True when `className` (from `type(of:)`, which hides KVO subclasses) is WebKit's real content-view class and
    /// safe to swizzle once.
    public static func canSwizzle(_ className: String) -> Bool {
        isContentView(className) && !isKVOSubclass(className)
    }

    /// True when a page on our own origin has not yet confirmed `closeKeyboard` and should be re-probed (for example
    /// once the web app mounts or before the keyboard opens).
    public static func shouldRetryProbe(offApp: Bool, barHidden: Bool) -> Bool {
        !offApp && !barHidden
    }

    /// A drag by (dx, dy) points closes the keyboard: far enough down, and more down than sideways. Upward drags
    /// leave it open.
    public static func closes(dx: Double, dy: Double) -> Bool {
        dy >= closeDistance && dy > abs(dx)
    }

    /// Matches iOS interactive keyboard dismissal: a downward drag closes the keyboard only once the finger reaches
    /// (or passes into) the keyboard's top edge, so scrolling back up a chat list or inside a textarea keeps typing.
    public static func reachesKeyboard(locationY: Double, keyboardTopY: Double?) -> Bool {
        guard let keyboardTopY else { return true }
        return locationY >= keyboardTopY - 24.0
    }

    /// Asks the page to close the keyboard (web/src/lib/keyboard.ts closeKeyboard): the field loses focus as usual, but
    /// a field that saves on blur keeps its draft unsaved.
    public static let closeScript = "window.__ticoCloseKeyboard && window.__ticoCloseKeyboard(); 0"

    /// Asked of each page once it has loaded: can it close the keyboard itself?
    public static let probeScript = "typeof window.__ticoCloseKeyboard === 'function'"

    /// The page answered `probeScript` with a yes: the bar comes off. A page from a server older than closeKeyboard
    /// (or one that answered nothing) keeps the bar, so its Done still closes the keyboard.
    public static func pageCloses(_ answer: Any?) -> Bool {
        (answer as? Bool) == true
    }
}
