import Foundation

// Memory with many companies (desktop/src/main/memory.ts). A phone keeps fewer pages warm than a desktop: the one on
// screen and the two shown most recently. Past that, the one shown longest ago is unloaded and loads again where it
// was when it is shown.

public enum MemoryPool {
    public static let maxLive = 3

    public struct ViewUse: Equatable, Sendable {
        public let id: String
        public let loaded: Bool
        public let shownAt: Double
        public let inCall: Bool

        public init(id: String, loaded: Bool = true, shownAt: Double, inCall: Bool = false) {
            self.id = id
            self.loaded = loaded
            self.shownAt = shownAt
            self.inCall = inCall
        }
    }

    /// The loaded views to unload so that at most `max` stay loaded: oldest shown first, never `activeId` or the call's
    /// company (its page draws the call while it is warm).
    public static func viewsToUnload(_ views: [ViewUse], activeId: String?, max: Int = maxLive) -> [String] {
        let loaded = views.filter(\.loaded)
        let extra = loaded.count - max
        guard extra > 0 else { return [] }
        return Array(loaded.filter { $0.id != activeId && !$0.inCall }.sorted { $0.shownAt < $1.shownAt }.prefix(extra).map(\.id))
    }

    /// A memory warning: every loaded view but the one on screen goes, the call's company too. Swift owns the call's
    /// audio, so the call goes on; its page adopts it again (`calls.current()`) when it loads.
    public static func viewsToUnloadUnderPressure(_ views: [ViewUse], activeId: String?) -> [String] {
        views.filter { $0.loaded && $0.id != activeId }.sorted { $0.shownAt < $1.shownAt }.map(\.id)
    }

    /// The companies whose pages load at start: the active one first, then the others in list order, up to `max`.
    public static func loadAtStart(_ ids: [String], activeId: String?, max: Int = maxLive) -> [String] {
        let order = activeId.flatMap { ids.contains($0) ? [$0] + ids.filter { $0 != activeId } : nil } ?? ids
        return Array(order.prefix(max))
    }
}

/// A page whose web content keeps ending (a page that crashes WebKit as it loads) would reload forever: once it has
/// ended `limit` times within `window` seconds, it stays down and says so until the person tries again.
public struct CrashLoop: Equatable, Sendable {
    public static let window: Double = 60
    public static let limit = 2

    private var times: [Double] = []

    public init() {}

    /// Notes an end at `now`: true when the page should load again, false when it has ended too often to.
    public mutating func crashed(at now: Double) -> Bool {
        times = times.filter { now - $0 < Self.window } + [now]
        return times.count < Self.limit
    }
}

/// memory.ts's names.
public let MAX_LIVE = MemoryPool.maxLive
public func viewsToUnload(_ views: [MemoryPool.ViewUse], activeId: String?, max: Int = MemoryPool.maxLive) -> [String] {
    MemoryPool.viewsToUnload(views, activeId: activeId, max: max)
}
