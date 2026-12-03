import Foundation

// The app's one call (TicoIosCall.tla). Five phases, and two flags beside them, never multiplied into them: whether
// the call's page is attached (its web content may be gone while the call goes on) and whether CallKit has handed the
// app live audio. Swift owns the call; the web page draws it from the state pushed to it.

public enum CallEndReason: String, Equatable, Sendable {
    /// This person hung up (the page, the Lock Screen, the Dynamic Island).
    case left
    /// The same person joined from another device (LiveKit's duplicate identity): never reconnect over it.
    case takenOver = "taken_over"
    case roomDeleted = "room_deleted"
    case removed
    /// The connection could not come back (past the 300 s join token, or the network stayed down).
    case lost
    case micRefused = "mic-refused"
    /// No connection within 15 s of the microphone being granted.
    case timeout
    /// Another company started a call.
    case replaced

    /// The server ended it, not this phone.
    public var byServer: Bool {
        switch self {
        case .takenOver, .roomDeleted, .removed: true
        default: false
        }
    }

    /// The web page's phase for a call that ended this way (web/src/features/calls/session.ts Phase).
    public var webPhase: String {
        switch self {
        case .lost, .timeout: "lost"
        case .micRefused: "mic-refused"
        default: "ended"
        }
    }

    /// What a LiveKit disconnect means, by LiveKitErrorType's raw value: the server's own ends are terminal, anything
    /// else is a lost connection. None of them asks the page for a new token.
    public static func fromLiveKit(errorCode: Int?) -> CallEndReason {
        switch errorCode {
        case 500: .takenOver
        case 502: .removed
        case 503: .roomDeleted
        default: .lost
        }
    }
}

public struct CallMachine: Equatable, Sendable {
    public enum Phase: String, Equatable, Sendable {
        case ready, connecting, active, reconnecting, ending
    }

    public enum Event: Equatable, Sendable {
        /// The microphone is granted and CallKit accepted the start: connect (the 15 s timer starts now).
        case join(callId: String, companyId: String, muted: Bool)
        case micRefused
        case connected(at: Double)
        case networkDropped
        case reconnected
        /// The one way mute changes (CXSetMutedCallAction), whoever asked.
        case setMuted(Bool)
        case audioActivated
        case audioDeactivated
        case hangUp
        case ended(CallEndReason)
        case connectTimeout
        /// CallKit, the audio session and the Live Activity are released.
        case released
        case pageAttached(Bool)
    }

    public private(set) var phase: Phase = .ready
    public private(set) var callId: String?
    public private(set) var companyId: String?
    public private(set) var muted = false
    public private(set) var startedAt: Double?
    public private(set) var pageAttached = false
    public private(set) var audioActive = false
    public private(set) var endReason: CallEndReason?

    public init() {}

    public var isLive: Bool { phase != .ready }

    /// The web page's phase for the state as it is.
    public var webPhase: String {
        switch phase {
        case .ready: endReason?.webPhase ?? "idle"
        case .connecting: "joining"
        case .active: "live"
        case .reconnecting: "reconnecting"
        case .ending: endReason?.webPhase ?? "ended"
        }
    }

    /// Applies an event; false when the event does not apply in this phase (it changes nothing).
    @discardableResult
    public mutating func handle(_ event: Event) -> Bool {
        switch event {
        case let .join(id, company, startMuted):
            guard phase == .ready else { return false }
            phase = .connecting
            callId = id
            companyId = company
            muted = startMuted
            startedAt = nil
            endReason = nil
        case .micRefused:
            guard phase == .ready else { return false }
            endReason = .micRefused
        case let .connected(at):
            guard phase == .connecting else { return false }
            phase = .active
            startedAt = at
        case .networkDropped:
            guard phase == .active else { return false }
            phase = .reconnecting
        case .reconnected:
            guard phase == .reconnecting else { return false }
            phase = .active
        case let .setMuted(on):
            guard phase != .ready else { return false }
            muted = on
        case .audioActivated:
            guard phase != .ready else { return false }
            audioActive = true
        case .audioDeactivated:
            audioActive = false
        case .hangUp:
            guard phase != .ready, phase != .ending else { return false }
            phase = .ending
            endReason = .left
        case let .ended(reason):
            guard phase != .ready, phase != .ending else { return false }
            phase = .ending
            endReason = reason
        case .connectTimeout:
            guard phase == .connecting else { return false }
            phase = .ending
            endReason = .timeout
        case .released:
            guard phase == .ending else { return false }
            phase = .ready
            callId = nil
            companyId = nil
            startedAt = nil
            audioActive = false
            muted = false
        case let .pageAttached(on):
            pageAttached = on && phase != .ready
        }
        return true
    }
}

/// Audio levels go to the page at most ten times a second, and only while its call screen is on screen.
public struct LevelThrottle: Sendable {
    public let interval: Double
    var last: Double?

    public init(hz: Double = 10) { interval = 1 / hz }

    public mutating func allow(at now: Double, watching: Bool, foreground: Bool) -> Bool {
        guard watching, foreground else { return false }
        if let last, now - last < interval - 1e-9 { return false }
        last = now
        return true
    }
}
