import ActivityKit
import AVFoundation
import AVKit
import CallKit
import LiveKit
import Observation
import TicoCore
import UIKit

struct CallRefused: LocalizedError {
    let reason: String
    var errorDescription: String? { reason }
}

/// The app's one call. Swift owns the media (livekit/client-sdk-swift), the audio session (gated on CallKit's
/// didActivate and didDeactivate, never the SDK's own), the mute (every source goes through CXSetMutedCallAction) and
/// the Live Activity. The web page keeps every call screen and draws them from the state pushed to it (`calls.onState`).
/// The page fetched the join token with its own cookie and runs /join and /leave itself; nothing here asks it for a
/// new token: a call that cannot reconnect ends.
@MainActor
@Observable
final class CallManager: NSObject {
    private(set) var machine = CallMachine()
    private(set) var title = ""
    /// Whose shared screen is coming in, and its track: the page shows "View shared screen", `showScreen()` opens it.
    private(set) var screenSharer: String?
    @ObservationIgnored private(set) var screenTrack: VideoTrack?

    @ObservationIgnored private let provider: CXProvider
    @ObservationIgnored private let controller = CXCallController()
    @ObservationIgnored private var room: Room?
    @ObservationIgnored private var callUUID: UUID?
    @ObservationIgnored private var usesCallKit = false
    @ObservationIgnored private var connectTimer: Task<Void, Never>?
    @ObservationIgnored private var activity: Activity<CallActivityAttributes>?
    @ObservationIgnored private var levelTimer: Timer?
    @ObservationIgnored private var watchingLevels = false
    @ObservationIgnored private var throttle = LevelThrottle()
    @ObservationIgnored private var me: String?
    @ObservationIgnored private var others: [String] = []
    @ObservationIgnored private var speaking: [String] = []
    @ObservationIgnored private var mutedIds: [String] = []
    @ObservationIgnored private var caption: [String: String]?

    static let connectTimeout: Duration = .seconds(15)

    override init() {
        let config = CXProviderConfiguration()
        config.supportsVideo = false
        config.maximumCallGroups = 1
        config.maximumCallsPerCallGroup = 1
        config.supportedHandleTypes = [.generic]
        // A Recents entry would call back into a call that no longer exists.
        config.includesCallsInRecents = false
        provider = CXProvider(configuration: config)
        super.init()
        provider.setDelegate(self, queue: nil)
        // CallKit, not the SDK, decides when audio runs.
        AudioManager.shared.audioSession.isAutomaticConfigurationEnabled = false
        try? AudioManager.shared.setEngineAvailability(.none)
        CallIntentRelay.toggleMute = { [weak self] in
            guard let self else { return }
            try? await self.setMuted(!self.machine.muted)
        }
        CallIntentRelay.hangUp = { [weak self] in
            await self?.leave()
        }
    }

    var ownerCompanyId: String? { machine.isLive ? machine.companyId : nil }

    // MARK: Launch

    /// Live Activities a crash left behind are ended at launch.
    func sweepOrphanActivities() {
        guard !machine.isLive else { return }
        for orphan in Activity<CallActivityAttributes>.activities {
            Task { await orphan.end(nil, dismissalPolicy: .immediate) }
        }
    }

    // MARK: From the page

    func join(companyId: String, _ args: CallJoin) async throws {
        if machine.isLive {
            if machine.companyId == companyId && machine.callId == args.callId { return }
            // Another company's call (or another call) ends cleanly first, and its page is told.
            await end(.replaced)
        }
        // The microphone prompt comes before the 15 s timer, so reading it never times the call out.
        guard await AVAudioApplication.requestRecordPermission() else {
            machine.handle(.micRefused)
            pushState(to: companyId)
            throw CallRefused(reason: "mic-refused")
        }
        guard machine.handle(.join(callId: args.callId, companyId: companyId, muted: args.muted)) else {
            throw CallRefused(reason: "busy")
        }
        title = args.title
        resetRoomState()
        let uuid = UUID()
        callUUID = uuid
        pushState()
        let start = CXStartCallAction(call: uuid, handle: CXHandle(type: .generic, value: "Tico call"))
        start.isVideo = false
        do {
            try await controller.request(CXTransaction(action: start))
            usesCallKit = true
        } catch {
            // No CallKit (a simulator): the app runs the audio session itself.
            usesCallKit = false
            configureAudioSession()
            try? AVAudioSession.sharedInstance().setActive(true)
            audioActivated()
        }
        try await connect(args)
    }

    func leave() async {
        guard machine.isLive else { return }
        if usesCallKit, let uuid = callUUID {
            do {
                try await controller.request(CXTransaction(action: CXEndCallAction(call: uuid)))
                return
            } catch {}
        }
        await end(.left)
    }

    func setMuted(_ on: Bool) async throws {
        guard machine.isLive else { return }
        if usesCallKit, let uuid = callUUID {
            try await controller.request(CXTransaction(action: CXSetMutedCallAction(call: uuid, muted: on)))
        } else {
            applyMute(on)
        }
    }

    /// The system's audio route picker, in place of a browser's microphone menu.
    func showRoutes() {
        let picker = AVRoutePickerView(frame: .zero)
        picker.isHidden = true
        UIApplication.shared.keyWindow?.addSubview(picker)
        if let button = picker.subviews.compactMap({ $0 as? UIButton }).first {
            button.sendActions(for: .touchUpInside)
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) { picker.removeFromSuperview() }
    }

    func showScreen() {
        guard screenTrack != nil else { return }
        AppModel.shared.sheet = .screenShare
    }

    func watchLevels(_ on: Bool) {
        watchingLevels = on
        levelTimer?.invalidate()
        levelTimer = nil
        guard on else { return }
        levelTimer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.sendLevels() }
        }
    }

    /// The call for a page that loaded again (a reload, web content iOS ended): it adopts the call, with no second /join.
    func current(for companyId: String) -> Any {
        guard machine.isLive, machine.companyId == companyId, let callId = machine.callId else { return NSNull() }
        return ["callId": callId, "state": statePatch()] as [String: Any]
    }

    func pageAttached(_ companyId: String) {
        guard machine.companyId == companyId else { return }
        machine.handle(.pageAttached(true))
    }

    func pageDetached(_ companyId: String) {
        guard machine.companyId == companyId else { return }
        machine.handle(.pageAttached(false))
    }

    /// The page's person is signing out, or the company is being removed: its call ends.
    func endIfOwned(by companyId: String) async {
        guard machine.isLive, machine.companyId == companyId else { return }
        await leave()
    }

    // MARK: Media

    private func connect(_ args: CallJoin) async throws {
        let room = Room(delegate: self)
        self.room = room
        connectTimer?.cancel()
        connectTimer = Task { @MainActor [weak self] in
            try? await Task.sleep(for: Self.connectTimeout)
            guard !Task.isCancelled, let self, self.machine.phase == .connecting else { return }
            await self.end(.timeout)
        }
        do {
            try await room.connect(url: args.url, token: args.token, connectOptions: ConnectOptions(autoSubscribe: true, reconnectAttempts: 5))
        } catch {
            connectTimer?.cancel()
            if machine.phase == .connecting {
                await end(CallEndReason.fromLiveKit(errorCode: (error as? LiveKitError)?.type.rawValue))
            }
            throw CallRefused(reason: machine.endReason?.rawValue ?? "lost")
        }
        connectTimer?.cancel()
        guard machine.handle(.connected(at: Date().timeIntervalSince1970)) else { throw CallRefused(reason: "ended") }
        if usesCallKit, let uuid = callUUID { provider.reportOutgoingCall(with: uuid, connectedAt: Date()) }
        me = room.localParticipant.identity?.stringValue
        others = room.remoteParticipants.values.compactMap { $0.identity?.stringValue }
        _ = try? await room.localParticipant.setMicrophone(enabled: !machine.muted)
        startActivity()
        pushState()
    }

    private func applyMute(_ on: Bool) {
        guard machine.handle(.setMuted(on)) else { return }
        if let room {
            Task { _ = try? await room.localParticipant.setMicrophone(enabled: !on) }
        }
        updateActivity()
        pushState()
    }

    /// Ends the call for `reason` and releases CallKit, the audio session and the Live Activity. A call CallKit itself
    /// is ending (its End action) is not reported back to it.
    func end(_ reason: CallEndReason, fromEndAction: Bool = false) async {
        let event: CallMachine.Event = reason == .left ? .hangUp : reason == .timeout ? .connectTimeout : .ended(reason)
        guard machine.handle(event) else { return }
        pushState()
        if usesCallKit, !fromEndAction, let uuid = callUUID {
            let why: CXCallEndedReason = reason.byServer ? .remoteEnded : reason == .left || reason == .replaced ? .remoteEnded : .failed
            provider.reportCall(with: uuid, endedAt: Date(), reason: why)
        }
        await finish()
    }

    private func finish() async {
        connectTimer?.cancel()
        watchLevels(false)
        let room = self.room
        self.room = nil
        await room?.disconnect()
        if let activity {
            await activity.end(nil, dismissalPolicy: .immediate)
            self.activity = nil
        }
        if !usesCallKit {
            try? AudioManager.shared.setEngineAvailability(.none)
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
            machine.handle(.audioDeactivated)
        }
        let owner = machine.companyId
        screenTrack = nil
        screenSharer = nil
        if AppModel.shared.sheet == .screenShare { AppModel.shared.sheet = nil }
        machine.handle(.released)
        callUUID = nil
        usesCallKit = false
        if let owner { pushState(to: owner) }
    }

    private func configureAudioSession() {
        let session = AVAudioSession.sharedInstance()
        try? session.setCategory(.playAndRecord, mode: .voiceChat, options: [.allowBluetoothHFP, .allowBluetoothA2DP])
    }

    private func audioActivated() {
        machine.handle(.audioActivated)
        try? AudioManager.shared.setEngineAvailability(.default)
    }

    private func resetRoomState() {
        me = nil
        others = []
        speaking = []
        mutedIds = []
        caption = nil
        screenTrack = nil
        screenSharer = nil
    }

    // MARK: To the page

    private func statePatch() -> [String: Any] {
        var patch: [String: Any] = [
            "callId": machine.callId ?? NSNull(),
            "phase": machine.webPhase,
            "muted": machine.muted,
            "me": me ?? NSNull(),
            "others": others,
            "speaking": speaking,
            "mutedIds": mutedIds,
            "audioBlocked": false,
            "devices": [Any](),
            "deviceId": NSNull(),
            "startedAt": machine.startedAt.map { $0 * 1000 } ?? NSNull(),
            "sharing": false,
            "screen": screenSharer ?? NSNull(),
            "caption": caption ?? NSNull(),
        ]
        if let reason = machine.endReason, machine.phase == .ending || machine.phase == .ready {
            patch["ended"] = ["reason": reason.rawValue, "byServer": reason.byServer]
        }
        return patch
    }

    /// Only the call's own company's page hears about the call.
    private func pushState(to companyId: String? = nil) {
        guard let owner = companyId ?? machine.companyId else { return }
        AppModel.shared.pool.session(owner)?.push("calls", statePatch())
    }

    private func sendLevels() {
        guard let room, let owner = machine.companyId else { return }
        let foreground = UIApplication.shared.applicationState == .active && AppModel.shared.pool.activeId == owner
        guard throttle.allow(at: Date().timeIntervalSince1970, watching: watchingLevels, foreground: foreground) else { return }
        var levels: [String: Double] = [:]
        if let id = room.localParticipant.identity?.stringValue { levels[id] = Double(room.localParticipant.audioLevel) }
        for p in room.remoteParticipants.values {
            if let id = p.identity?.stringValue { levels[id] = Double(p.audioLevel) }
        }
        AppModel.shared.pool.session(owner)?.push("calls", ["levels": levels])
    }

    // MARK: Live Activity

    private func startActivity() {
        guard activity == nil, ActivityAuthorizationInfo().areActivitiesEnabled else { return }
        let state = CallActivityAttributes.ContentState(startedAt: Date(), muted: machine.muted)
        activity = try? Activity.request(attributes: CallActivityAttributes(), content: .init(state: state, staleDate: nil), pushType: nil)
    }

    private func updateActivity() {
        guard let activity else { return }
        let started = machine.startedAt.map { Date(timeIntervalSince1970: $0) }
        let state = CallActivityAttributes.ContentState(startedAt: started, muted: machine.muted)
        Task { await activity.update(.init(state: state, staleDate: nil)) }
    }
}

extension CallManager: CXProviderDelegate {
    nonisolated func providerDidReset(_ provider: CXProvider) {
        Task { @MainActor in await self.end(.lost) }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXStartCallAction) {
        // Fulfilled at once: connecting never waits for didActivate.
        MainActor.assumeIsolated {
            self.configureAudioSession()
            provider.reportOutgoingCall(with: action.callUUID, startedConnectingAt: Date())
        }
        action.fulfill()
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXSetMutedCallAction) {
        let muted = action.isMuted
        MainActor.assumeIsolated { self.applyMute(muted) }
        action.fulfill()
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
        Task { @MainActor in await self.end(.left, fromEndAction: true) }
        action.fulfill()
    }

    nonisolated func provider(_ provider: CXProvider, didActivate audioSession: AVAudioSession) {
        MainActor.assumeIsolated { self.audioActivated() }
    }

    nonisolated func provider(_ provider: CXProvider, didDeactivate audioSession: AVAudioSession) {
        MainActor.assumeIsolated {
            try? AudioManager.shared.setEngineAvailability(.none)
            self.machine.handle(.audioDeactivated)
        }
    }
}

extension CallManager: RoomDelegate {
    nonisolated func room(_ room: Room, didUpdateConnectionState connectionState: ConnectionState, from oldConnectionState: ConnectionState) {
        Task { @MainActor in
            guard room === self.room else { return }
            switch connectionState {
            case .reconnecting: if self.machine.handle(.networkDropped) { self.pushState() }
            case .connected: if self.machine.handle(.reconnected) { self.pushState() }
            default: break
            }
        }
    }

    nonisolated func room(_ room: Room, didDisconnectWithError error: LiveKitError?) {
        let code = error?.type.rawValue
        Task { @MainActor in
            guard room === self.room, self.machine.phase == .active || self.machine.phase == .reconnecting else { return }
            // Duplicate identity (the desktop took the call), a deleted room, a removal, or a connection that could
            // not come back: the call ends here, with no new token asked of the page.
            await self.end(CallEndReason.fromLiveKit(errorCode: code))
        }
    }

    nonisolated func room(_ room: Room, participantDidConnect participant: RemoteParticipant) {
        Task { @MainActor in self.refreshParticipants(room) }
    }

    nonisolated func room(_ room: Room, participantDidDisconnect participant: RemoteParticipant) {
        Task { @MainActor in self.refreshParticipants(room) }
    }

    nonisolated func room(_ room: Room, didUpdateSpeakingParticipants participants: [Participant]) {
        let ids = participants.compactMap { $0.identity?.stringValue }
        Task { @MainActor in
            guard room === self.room else { return }
            self.speaking = ids
            self.pushState()
        }
    }

    nonisolated func room(_ room: Room, participant: Participant, trackPublication: TrackPublication, didUpdateIsMuted isMuted: Bool) {
        Task { @MainActor in self.refreshParticipants(room) }
    }

    nonisolated func room(_ room: Room, participant: Participant, trackPublication: TrackPublication,
                          didReceiveTranscriptionSegments segments: [TranscriptionSegment])
    {
        guard let text = segments.last?.text, !text.isEmpty else { return }
        let who = participant.identity?.stringValue ?? ""
        Task { @MainActor in
            guard room === self.room else { return }
            self.caption = ["who": who, "text": String(text.suffix(500))]
            self.pushState()
        }
    }

    nonisolated func room(_ room: Room, participant: RemoteParticipant, didSubscribeTrack publication: RemoteTrackPublication) {
        guard publication.source == .screenShareVideo, let track = publication.track as? VideoTrack else { return }
        let who = participant.identity?.stringValue
        Task { @MainActor in
            guard room === self.room else { return }
            self.screenTrack = track
            self.screenSharer = who
            self.pushState()
        }
    }

    nonisolated func room(_ room: Room, participant: RemoteParticipant, didUnsubscribeTrack publication: RemoteTrackPublication) {
        guard publication.source == .screenShareVideo else { return }
        Task { @MainActor in
            guard room === self.room else { return }
            self.screenTrack = nil
            self.screenSharer = nil
            if AppModel.shared.sheet == .screenShare { AppModel.shared.sheet = nil }
            self.pushState()
        }
    }

    private func refreshParticipants(_ room: Room) {
        guard room === self.room else { return }
        let remote = Array(room.remoteParticipants.values)
        others = remote.compactMap { $0.identity?.stringValue }
        mutedIds = remote.filter { p in
            p.trackPublications.values.contains { $0.source == .microphone && $0.isMuted }
        }.compactMap { $0.identity?.stringValue }
        pushState()
    }
}
