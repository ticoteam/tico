import ActivityKit
import AppIntents
import Foundation

/// The call's Live Activity. It names no company and no call: the Lock Screen and the Dynamic Island show "Tico call",
/// a timer, Mute and Hang up.
struct CallActivityAttributes: ActivityAttributes {
    struct ContentState: Codable, Hashable {
        /// Nil until the call connects.
        var startedAt: Date?
        var muted: Bool
    }
}

/// The app's handlers for the Live Activity's buttons. The intents run in the app's process (LiveActivityIntent), where
/// CallManager sets these; in the widget extension they stay nil and the buttons only describe themselves.
@MainActor
enum CallIntentRelay {
    static var toggleMute: (() async -> Void)?
    static var hangUp: (() async -> Void)?
}

struct ToggleMuteCallIntent: LiveActivityIntent {
    static let title: LocalizedStringResource = "Mute or unmute the call"
    static let isDiscoverable = false

    init() {}

    func perform() async throws -> some IntentResult {
        await CallIntentRelay.toggleMute?()
        return .result()
    }
}

struct HangUpCallIntent: LiveActivityIntent {
    static let title: LocalizedStringResource = "Hang up the call"
    static let isDiscoverable = false

    init() {}

    func perform() async throws -> some IntentResult {
        await CallIntentRelay.hangUp?()
        return .result()
    }
}
