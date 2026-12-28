import Foundation

// The app's one call (TicoIosCall.tla). Five phases, and two flags beside them, never multiplied into them: whether
// the call's page is attached (its web content may be gone while the call goes on) and whether CallKit has handed the
// app live audio. Swift owns the call; the web page draws it from the state pushed to it.

public enum CallEndReason: String, Equatable, Sendable {
    /// This person hung up from the system (the Lock Screen, the Dynamic Island, an App Intent).
    case left
    /// The same person joined from another device (LiveKit's duplicate identity): never reconnect over it.
    case duplicateIdentity = "duplicate-identity"
    /// The server took this person out of the room.
    case removed
    /// The media server went away.
    case serverShutdown = "server-shutdown"
    /// The room was closed for everyone.
    case roomDeleted = "room-deleted"
    /// The connection could not come back (past the 300 s join token, the network stayed down, the media failed).
    case lost
    case micRefused = "mic-refused"
    case noMic = "no-mic"
    /// No connection within 15 s of the microphone being granted.
    case timeout
    /// Another join (another company's, or a newer attempt) took the app's one call.
    case replaced
    /// The room said this phone is someone other than the actor the page joined for: nothing was published.
    case identityMismatch = "identity-mismatch"
    /// CallKit refused to start the call on a device.
    case callKitRefused = "callkit-refused"

    /// The server closed the room for everyone (LiveKit's ROOM_DELETED), and only that.
    public var byServer: Bool { self == .roomDeleted }

    /// What the page is told (web/src/desktop NativeCallPatch.ended). The server's own reasons (the room closed, me
    /// joined elsewhere, taken out, the server gone) it already knows; local system hang-ups (.left, .replaced) tell
    /// the page to end cleanly and notify /leave; anything else is "dropped": the server still lists me until I leave.
    public var ended: (reason: String, byServer: Bool) {
        switch self {
        case .roomDeleted, .duplicateIdentity, .removed, .serverShutdown: (rawValue, byServer)
        case .left, .replaced: (rawValue, false)
        default: ("dropped", false)
        }
    }

    /// The web page's phase for a call that ended this way (web/src/features/calls/session.ts Phase).
    public var webPhase: String {
        switch self {
        case .left, .roomDeleted: "ended"
        case .micRefused: "mic-refused"
        case .noMic: "no-mic"
        default: "lost"
        }
    }

    /// What a LiveKit disconnect means, by LiveKitErrorType's raw value, as session.ts reads the web SDK's
    /// DisconnectReason: the server's own ends are terminal, anything else (no reason, the signal, a timeout, the
    /// media, a state mismatch, a failed join) is a lost connection. None of them asks the page for a new token.
    public static func fromLiveKit(errorCode: Int?) -> CallEndReason {
        switch errorCode {
        case 500: .duplicateIdentity
        case 501: .serverShutdown
        case 502: .removed
        case 503: .roomDeleted
        default: .lost
        }
    }

    /// A LiveKit error opening the microphone (deviceAccessDenied, deviceNotFound), as the page's mic phases.
    public static func microphone(errorCode: Int?) -> CallEndReason? {
        switch errorCode {
        case 705: .micRefused
        case 701: .noMic
        default: nil
        }
    }
}

/// One join the page asked for, reserved before anything waits. Every later step (a permission answer, CallKit, the
/// room's connect, a LiveKit or CallKit callback) checks it is still the call's own ticket, so a join that was
/// cancelled or replaced never advances, and never publishes audio into the call that replaced it.
public struct CallTicket: Equatable, Hashable, Sendable {
    public let callId: String
    public let companyId: String
    /// The signed-in actor the page joined for: the identity the room must give this phone.
    public let me: String
    /// The page's number for this join.
    public let attempt: Int
    /// CallKit's id for this call.
    public let uuid: UUID
    /// The app's own count of joins, unique even when a page repeats an attempt.
    public let serial: Int
}

/// The reservations: at most one ticket is current. A new join replaces it; a leave or a removed company cancels it.
public struct CallTickets: Sendable {
    public private(set) var current: CallTicket?
    private var serial = 0

    public init() {}

    public mutating func reserve(callId: String, companyId: String, me: String, attempt: Int, uuid: UUID = UUID()) -> CallTicket {
        serial += 1
        let ticket = CallTicket(callId: callId, companyId: companyId, me: me, attempt: attempt, uuid: uuid, serial: serial)
        current = ticket
        return ticket
    }

    public func isCurrent(_ ticket: CallTicket?) -> Bool { ticket != nil && ticket == current }

    public mutating func cancel(_ ticket: CallTicket) {
        if current == ticket { current = nil }
    }

    /// Cancels the reservation of one company (signing out, removed), or of any company.
    public mutating func cancel(companyId: String? = nil) {
        if let current, companyId == nil || current.companyId == companyId { self.current = nil }
    }
}

public struct CallMachine: Equatable, Sendable {
    public enum Phase: String, Equatable, Sendable {
        case ready, connecting, active, reconnecting, ending
    }

    public enum Event: Equatable, Sendable {
        /// The microphone is granted and CallKit accepted the start: connect (the 15 s timer starts now).
        case join(CallTicket, muted: Bool)
        /// The join was refused before it started (the microphone).
        case refused(CallEndReason)
        /// The room connected, and gave this phone `identity`: anyone but the ticket's actor ends the call.
        case connected(at: Double, identity: String?)
        case networkDropped
        case reconnected
        /// The one way mute changes (CXSetMutedCallAction), once the media change settled: what the microphone is.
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
    public private(set) var ticket: CallTicket?
    public private(set) var muted = false
    public private(set) var startedAt: Double?
    public private(set) var pageAttached = false
    public private(set) var audioActive = false
    public private(set) var endReason: CallEndReason?

    public init() {}

    public var isLive: Bool { phase != .ready }
    public var callId: String? { ticket?.callId }
    public var companyId: String? { ticket?.companyId }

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
        case let .join(next, startMuted):
            guard phase == .ready else { return false }
            phase = .connecting
            ticket = next
            muted = startMuted
            startedAt = nil
            endReason = nil
        case let .refused(reason):
            guard phase == .ready, reason == .micRefused || reason == .noMic else { return false }
            endReason = reason
        case let .connected(at, identity):
            guard phase == .connecting, let ticket else { return false }
            guard let identity, identity == ticket.me else {
                phase = .ending
                endReason = .identityMismatch
                return true
            }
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
            ticket = nil
            startedAt = nil
            audioActive = false
            muted = false
            pageAttached = false
        case let .pageAttached(on):
            pageAttached = on && phase != .ready
        }
        return true
    }
}

/// Who is in the room, as the page's store holds it (session.ts people()): the call's agents speak through one
/// participant of their own (`tico-recorder-…`), which is the call's voice, never one of the others.
public struct CallPeople: Equatable, Sendable {
    public static let voicePrefix = "tico-recorder-"

    public let others: [String]
    public let voice: String?
    public let mutedIds: [String]

    public init(others: [String], voice: String?, mutedIds: [String]) {
        self.others = others
        self.voice = voice
        self.mutedIds = mutedIds
    }

    /// `remote`: each remote participant's identity, and whether its microphone is on.
    public static func split(_ remote: [(identity: String, microphoneOn: Bool)]) -> CallPeople {
        let others = remote.filter { !$0.identity.hasPrefix(voicePrefix) }
        return CallPeople(others: others.map(\.identity),
                          voice: remote.first { $0.identity.hasPrefix(voicePrefix) }?.identity,
                          mutedIds: others.filter { !$0.microphoneOn }.map(\.identity))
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

/// What the app sends the page about its call (web/src/desktop NativeCallPatch and current()). Every patch names the
/// call and the page's attempt, levels alone included: the page drops anything about another call or attempt.
public enum CallPatch {
    public static func state(_ machine: CallMachine, people: CallPeople, speaking: [String], caption: [String: String]?,
                             screen: String?) -> [String: Any]
    {
        var patch: [String: Any] = [
            "phase": machine.webPhase,
            "muted": machine.muted,
            "me": machine.ticket?.me ?? NSNull(),
            "others": people.others,
            "voice": people.voice ?? NSNull(),
            "speaking": speaking,
            "mutedIds": people.mutedIds,
            "caption": caption ?? NSNull(),
            "startedAt": machine.startedAt.map { $0 * 1000 } ?? NSNull(),
            "screen": screen ?? NSNull(),
        ]
        if let ticket = machine.ticket { patch.merge(about(ticket)) { _, new in new } }
        return patch
    }

    public static func levels(_ levels: [String: Double], for ticket: CallTicket) -> [String: Any] {
        about(ticket).merging(["levels": levels]) { _, new in new }
    }

    public static func ended(_ reason: CallEndReason, for ticket: CallTicket) -> [String: Any] {
        let ended = reason.ended
        return about(ticket).merging(["ended": ["reason": ended.reason, "byServer": ended.byServer]]) { _, new in new }
    }

    /// `calls.current()`: the call and attempt, the actor it was joined for, and its state.
    public static func current(_ ticket: CallTicket, state: [String: Any]) -> [String: Any] {
        ["callId": ticket.callId, "attempt": ticket.attempt, "me": ticket.me, "state": state]
    }

    static func about(_ ticket: CallTicket) -> [String: Any] {
        ["callId": ticket.callId, "attempt": ticket.attempt]
    }
}
