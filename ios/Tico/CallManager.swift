import ActivityKit
import AVFoundation
import AVKit
import CallKit
import LiveKit
import Observation
import os
import TicoCore
import UIKit

/// Why a join was refused: the page reads the message (session.ts micPhase takes 'mic-refused' and 'no-mic').
struct CallRefused: LocalizedError {
    let reason: String
    var errorDescription: String? { reason }

    init(reason: String) { self.reason = reason }
    init(_ end: CallEndReason) { reason = end.rawValue }

    static let cancelled = CallRefused(reason: "cancelled")
    static let busy = CallRefused(reason: "busy")
}

/// The app's one call. Swift owns the media (livekit/client-sdk-swift), the audio session (gated on CallKit's
/// didActivate and didDeactivate, never the SDK's own), the mute (every source goes through CXSetMutedCallAction) and
/// the Live Activity. The web page keeps every call screen and draws them from the state pushed to it (`calls.onState`).
/// The page fetched the join token with its own cookie and runs /join and /leave itself; nothing here asks it for a
/// new token: a call that cannot reconnect ends.
///
/// Each join is reserved as a ticket (TicoCore CallTicket: the call, the company, the page's actor and attempt, and
/// CallKit's UUID) before anything waits. Every continuation, LiveKit event and CallKit callback checks the ticket is
/// still the call's own, so a join that was cancelled or replaced never moves the call that replaced it.
@MainActor
@Observable
final class CallManager: NSObject {
    private(set) var machine = CallMachine()
    private(set) var title = ""
    /// Whose shared screen is coming in, and its track: the page shows "View shared screen", `showScreen()` opens it.
    private(set) var screenSharer: String?
    private(set) var screenTrack: VideoTrack?

    @ObservationIgnored private var provider: CXProvider?
    @ObservationIgnored private var controller: CXCallController?
    @ObservationIgnored private var audioConfigured = false
    @ObservationIgnored private var tickets = CallTickets()
    @ObservationIgnored private var room: Room?
    /// The ticket `room` was made for.
    @ObservationIgnored private var roomTicket: CallTicket?
    /// The call a page holds: its join was answered, or a reloaded page took it over (`current()`). Only such a call's
    /// end is pushed as `ended`; before that, the join's own refusal tells the page.
    @ObservationIgnored private var held: CallTicket?
    @ObservationIgnored private var usesCallKit = false
    @ObservationIgnored private var connectTimer: Task<Void, Never>?
    /// The release of the call that is ending: a new join waits for it.
    @ObservationIgnored private var releasing: Task<Void, Never>?
    /// The last mute in line: mutes run one at a time.
    @ObservationIgnored private var muting: Task<Void, Never>?
    @ObservationIgnored private var activity: Activity<CallActivityAttributes>?
    /// Moves the Live Activity's stale date on while the call lasts, so only a call the app stopped tending goes stale.
    @ObservationIgnored private var activityKeeper: Task<Void, Never>?
    /// The call CallKit last gave live audio.
    @ObservationIgnored private var audioTicket: CallTicket?
    /// Short window while a replaced CallKit call's late `didDeactivate` is still expected; bounded so a real
    /// subsequent system interruption (Siri, alarm, phone call) is never ignored.
    @ObservationIgnored private var replacedDeactivationDeadline: ContinuousClock.Instant?
    /// The system route picker on screen, kept until it says it closed.
    @ObservationIgnored private var routePicker: AVRoutePickerView?
    @ObservationIgnored private var levelTimer: Timer?
    @ObservationIgnored private var watchingLevels = false
    @ObservationIgnored private var lastLevelsZero = false
    @ObservationIgnored private var needsStatePush = false
    @ObservationIgnored private var throttle = LevelThrottle()
    @ObservationIgnored private var people = CallPeople(others: [], voice: nil, mutedIds: [])
    @ObservationIgnored private var speaking: [String] = []
    @ObservationIgnored private var caption: [String: String]?

    static let connectTimeout: Duration = .seconds(15)
    /// A Live Activity not refreshed for this long reads as ended: the app crashed or was killed with the call.
    static let activityStaleAfter: TimeInterval = 3600
    static let activityRefresh: Duration = .seconds(1800)
    private static let log = Logger(subsystem: "team.tico.ios", category: "calls")

    override init() {
        super.init()
        // Defer CallKit + LiveKit AudioManager initialization until the first call join so cold launch
        // does not spin up WebRTC / VideoToolbox / BoringSSL threads on the main thread.
        CallIntentRelay.toggleMute = { [weak self] in
            guard let self else { return }
            try? await self.setMuted(!self.machine.muted)
        }
        CallIntentRelay.hangUp = { [weak self] in
            await self?.leave()
        }
    }

    private func prepareCallStack() {
        if provider == nil {
            let config = CXProviderConfiguration()
            config.supportsVideo = false
            config.maximumCallGroups = 1
            config.maximumCallsPerCallGroup = 1
            config.supportedHandleTypes = [.generic]
            // A Recents entry would call back into a call that no longer exists.
            config.includesCallsInRecents = false
            let p = CXProvider(configuration: config)
            p.setDelegate(self, queue: nil)
            provider = p
        }
        if controller == nil {
            controller = CXCallController()
        }
        if !audioConfigured {
            // CallKit, not the SDK, decides when audio runs.
            AudioManager.shared.audioSession.isAutomaticConfigurationEnabled = false
            try? AudioManager.shared.setEngineAvailability(.none)
            audioConfigured = true
        }
    }

    /// Includes a join waiting on permission and the native call winding down.
    var microphoneBusy: Bool { tickets.current != nil || machine.isLive }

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

    func join(from session: CompanySession, _ args: CallJoin) async throws {
        // A warm page may finish fetching a meeting token after the person switched companies.
        guard session.activePage else { throw CallRefused.cancelled }
        let companyId = session.companyId
        prepareCallStack()
        if let same = tickets.current, same.companyId == companyId, same.callId == args.callId, same.attempt == args.attempt, same.me == args.me {
            // The same join asked twice: the call it started is the answer, or it is still on its way.
            if held == same, machine.ticket == same, machine.phase == .active || machine.phase == .reconnecting { return }
            throw CallRefused.busy
        }
        // Reserved before anything waits: from here on, every step checks this ticket is still the call's.
        let ticket = tickets.reserve(callId: args.callId, companyId: companyId, me: args.me, attempt: args.attempt)
        do {
            // Whatever call the app holds (another company's, an earlier attempt) ends cleanly first, its page told.
            if let earlier = machine.ticket { await end(.replaced, for: earlier) }
            await releasing?.value
            try check(ticket)
            guard session.activePage else { throw CallRefused.cancelled }
            await session.yieldMicrophone()
            try check(ticket)
            guard session.activePage else { throw CallRefused.cancelled }
            try await microphone(for: ticket)
            guard machine.handle(.join(ticket, muted: args.muted)) else { throw CallRefused.busy }
            title = args.title
            resetRoomState()
            pushState(ticket)
            try await startCallKit(ticket)
            try await connect(args, ticket)
            held = ticket
        } catch {
            if machine.ticket == ticket {
                await end((error as? CallRefused).flatMap { CallEndReason(rawValue: $0.reason) } ?? .lost, for: ticket)
            }
            tickets.cancel(ticket)
            throw error
        }
    }

    /// The page's Leave (`companyId`: only that company's call), or the system's hang-up (any). A join still on its
    /// way for that company is cancelled too.
    func leave(companyId: String? = nil) async {
        tickets.cancel(companyId: companyId)
        guard let ticket = machine.ticket, machine.phase != .ending, companyId == nil || ticket.companyId == companyId else { return }
        if usesCallKit, let controller {
            do {
                try await controller.request(CXTransaction(action: CXEndCallAction(call: ticket.uuid)))
                return
            } catch {}
        }
        await end(.left, for: ticket)
    }

    func setMuted(_ on: Bool) async throws {
        guard let ticket = machine.ticket, machine.phase != .ending else { return }
        if usesCallKit, let controller {
            try await controller.request(CXTransaction(action: CXSetMutedCallAction(call: ticket.uuid, muted: on)))
        } else {
            _ = await applyMute(on, for: ticket)
        }
    }

    /// The system's audio route picker, in place of a browser's microphone menu.
    /// The hidden picker stays in the window while its menu is up (removing it early closes the menu on some devices),
    /// and goes when the picker says the menu closed.
    func showRoutes() {
        routePicker?.removeFromSuperview()
        let picker = AVRoutePickerView(frame: .zero)
        picker.isHidden = true
        picker.prioritizesVideoDevices = false
        picker.delegate = self
        UIApplication.shared.keyWindow?.addSubview(picker)
        routePicker = picker
        picker.subviews.compactMap { $0 as? UIButton }.first?.sendActions(for: .touchUpInside)
    }

    func showScreen() {
        guard screenTrack != nil else { return }
        AppModel.shared.sheet = .screenShare
    }

    func watchLevels(_ on: Bool) {
        watchingLevels = on
        if on { lastLevelsZero = false }
        syncLevelTimer()
    }

    /// Pauses background WebView polling while the app is not active (saving 10 Hz wakeups on Lock Screen calls).
    func appBackgrounded() {
        levelTimer?.invalidate()
        levelTimer = nil
    }

    /// Flushes any deferred call-state updates and resumes level metering when the call's page returns to screen.
    func appVisibilityChanged() {
        if needsStatePush, let ticket = machine.ticket, isPageVisible(for: ticket.companyId) {
            pushState(ticket)
        }
        syncLevelTimer()
    }

    private func isPageVisible(for companyId: String) -> Bool {
        UIApplication.shared.applicationState == .active
            && AppModel.shared.pool.activeId == companyId
            && AppModel.shared.pool.session(companyId)?.bridgeReady == true
    }

    private func syncLevelTimer() {
        guard watchingLevels, let ticket = machine.ticket, machine.phase != .ending, isPageVisible(for: ticket.companyId) else {
            levelTimer?.invalidate()
            levelTimer = nil
            return
        }
        guard levelTimer == nil else { return }
        let timer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.sendLevels() }
        }
        timer.tolerance = 0.03
        levelTimer = timer
    }

    /// The call for a page that loaded again (a reload, web content iOS ended): it adopts the call, with no second
    /// /join, only when it is the actor's the call was joined for (session.ts adoptNativeCall).
    func current(for companyId: String) -> Any {
        guard let ticket = machine.ticket, ticket.companyId == companyId, machine.phase != .ending else { return NSNull() }
        held = ticket
        needsStatePush = false
        return CallPatch.current(ticket, state: statePatch())
    }

    func pageAttached(_ companyId: String) {
        guard machine.companyId == companyId else { return }
        machine.handle(.pageAttached(true))
        appVisibilityChanged()
    }

    func pageDetached(_ companyId: String) {
        guard machine.companyId == companyId else { return }
        machine.handle(.pageAttached(false))
        syncLevelTimer()
    }

    /// The page's person is signing out, or the company is being removed: its call ends, and a join on its way stops.
    /// Returns once that call's room is disconnected and everything is released, so the company's page and data store
    /// can go: CallKit runs an accepted End action on a later turn, and `leave` returns before it has.
    func endIfOwned(by companyId: String) async {
        let owned = machine.ticket.flatMap { $0.companyId == companyId ? $0 : nil }
        await leave(companyId: companyId)
        guard let owned else { return }
        // CallKit already has the End action, so it is not told again; a call already ending is only waited for.
        await end(.left, for: owned, fromEndAction: true)
    }

    // MARK: Joining

    private func check(_ ticket: CallTicket) throws {
        guard tickets.isCurrent(ticket) else { throw CallRefused.cancelled }
    }

    /// The ticket is still the reservation and the machine's call, and that call is not ending.
    private func checkLive(_ ticket: CallTicket) throws {
        guard tickets.isCurrent(ticket), machine.ticket == ticket, machine.phase != .ending else { throw CallRefused.cancelled }
    }

    /// The microphone prompt comes before the 15 s timer, so reading it never times the call out.
    private func microphone(for ticket: CallTicket) async throws {
        switch AVAudioApplication.shared.recordPermission {
        case .granted:
            break
        case .denied:
            throw refuse(.micRefused)
        default:
            let granted = await AVAudioApplication.requestRecordPermission()
            try check(ticket)
            guard granted else { throw refuse(.micRefused) }
        }
        guard AVAudioSession.sharedInstance().isInputAvailable else { throw refuse(.noMic) }
    }

    private func refuse(_ reason: CallEndReason) -> CallRefused {
        machine.handle(.refused(reason))
        return CallRefused(reason)
    }

    /// CallKit starts the call. On a device a refusal ends the join: the app never runs a call outside CallKit (its
    /// audio session, the Lock Screen, a phone call cutting in). Only the simulator, which has no CallKit, runs the
    /// audio session itself.
    private func startCallKit(_ ticket: CallTicket) async throws {
        let start = CXStartCallAction(call: ticket.uuid, handle: CXHandle(type: .generic, value: "Tico call"))
        start.isVideo = false
        var started = false
        if let controller {
            do {
                try await controller.request(CXTransaction(action: start))
                started = true
            } catch {
                #if !targetEnvironment(simulator)
                try checkLive(ticket)
                throw CallRefused(.callKitRefused)
                #endif
            }
        }
        guard (try? checkLive(ticket)) != nil else {
            // Cancelled while CallKit was starting it: CallKit's call goes too.
            if started { provider?.reportCall(with: ticket.uuid, endedAt: Date(), reason: .failed) }
            throw CallRefused.cancelled
        }
        usesCallKit = started
        if started { reportDetails(ticket) }
        #if targetEnvironment(simulator)
        if !started {
            configureAudioSession()
            try? AVAudioSession.sharedInstance().setActive(true)
            audioActivated()
        }
        #endif
    }

    /// What CallKit offers for the call. Without holding, iOS never offers "Hold & Accept" for a phone call coming in:
    /// a held call would keep CallKit's audio session and leave this one silent when it came back.
    private func reportDetails(_ ticket: CallTicket) {
        let update = CXCallUpdate()
        update.remoteHandle = CXHandle(type: .generic, value: "Tico call")
        update.localizedCallerName = title.isEmpty ? "Tico call" : title
        update.hasVideo = false
        update.supportsHolding = false
        update.supportsGrouping = false
        update.supportsUngrouping = false
        update.supportsDTMF = false
        provider?.reportCall(with: ticket.uuid, updated: update)
    }

    private func connect(_ args: CallJoin, _ ticket: CallTicket) async throws {
        let room = Room(delegate: self)
        self.room = room
        roomTicket = ticket
        connectTimer?.cancel()
        connectTimer = Task { @MainActor [weak self] in
            try? await Task.sleep(for: Self.connectTimeout)
            guard !Task.isCancelled, let self, self.machine.ticket == ticket, self.machine.phase == .connecting else { return }
            await self.end(.timeout, for: ticket)
        }
        do {
            try await room.connect(url: args.url, token: args.token, connectOptions: ConnectOptions(autoSubscribe: true, reconnectAttempts: 5))
        } catch {
            if machine.ticket == ticket, machine.phase == .connecting {
                await end(CallEndReason.fromLiveKit(errorCode: (error as? LiveKitError)?.type.rawValue), for: ticket)
            }
            throw CallRefused(reason: "lost")
        }
        guard (try? checkLive(ticket)) != nil, self.room === room else {
            // Ended or replaced while it connected: this room never carries audio.
            if self.room !== room { await room.disconnect() }
            throw CallRefused.cancelled
        }
        connectTimer?.cancel()
        // The room must say this phone is the actor the page joined for before any audio is published.
        machine.handle(.connected(at: Date().timeIntervalSince1970, identity: room.localParticipant.identity?.stringValue))
        guard machine.phase == .active else {
            if machine.endReason == .identityMismatch { release(ticket, .identityMismatch) }
            await releasing?.value
            throw CallRefused(.identityMismatch)
        }
        if usesCallKit {
            provider?.reportOutgoingCall(with: ticket.uuid, connectedAt: Date())
            reportDetails(ticket)
        }
        refreshParticipants(room)
        // The microphone is published through the mute line, so a mute asked meanwhile comes after it.
        let published = await applyMute(machine.muted, for: ticket)
        if let mic = CallEndReason.microphone(errorCode: (published.error as? LiveKitError)?.type.rawValue) {
            await end(mic, for: ticket)
            throw CallRefused(mic)
        }
        try checkLive(ticket)
        startActivity()
        pushState(ticket)
        syncLevelTimer()
    }

    // MARK: Mute

    /// Mutes run one at a time, each against the call it was asked for. Muting gates the microphone at once, so no
    /// audio goes out while the track change is on its way; unmuting turns the track on first and lifts the gate only
    /// once it is live. The page and the Live Activity are told what the microphone then is, never only what was asked.
    private func applyMute(_ on: Bool, for ticket: CallTicket) async -> (muted: Bool, error: Error?) {
        let before = muting
        let task = Task { @MainActor [weak self] () -> (muted: Bool, error: Error?) in
            await before?.value
            guard let self else { return (on, nil) }
            return await self.performMute(on, for: ticket)
        }
        muting = Task { _ = await task.value }
        return await task.value
    }

    private func performMute(_ on: Bool, for ticket: CallTicket) async -> (muted: Bool, error: Error?) {
        guard machine.ticket == ticket, machine.phase != .ending else { return (machine.muted, nil) }
        if on { AudioManager.shared.isMicrophoneMuted = true }
        guard machine.phase != .connecting, let room, roomTicket == ticket else {
            // Not in the room yet: it publishes as the call then is.
            machine.handle(.setMuted(on))
            pushState(ticket)
            return (on, nil)
        }
        var failure: Error?
        do {
            try await room.localParticipant.setMicrophone(enabled: !on)
        } catch {
            failure = error
        }
        guard machine.ticket == ticket, self.room === room, machine.phase != .ending else { return (on, failure) }
        if !on, failure == nil { AudioManager.shared.isMicrophoneMuted = false }
        let muted = AudioManager.shared.isMicrophoneMuted || !room.localParticipant.isMicrophoneEnabled()
        machine.handle(.setMuted(muted))
        updateActivity()
        pushState(ticket)
        return (muted, failure)
    }

    // MARK: Ending

    /// Ends `ticket`'s call for `reason` and releases CallKit, the audio session and the Live Activity; returns once
    /// released. Nothing happens when it is no longer the machine's call. A call CallKit itself is ending (its End
    /// action, a reset) is not reported back to it.
    func end(_ reason: CallEndReason, for ticket: CallTicket, fromEndAction: Bool = false) async {
        if machine.ticket == ticket {
            let event: CallMachine.Event = reason == .left ? .hangUp : reason == .timeout ? .connectTimeout : .ended(reason)
            if machine.handle(event) {
                Self.log.notice("call ended: \(reason.rawValue, privacy: .public)")
                release(ticket, reason, fromEndAction: fromEndAction)
            }
        }
        await releasing?.value
    }

    /// The machine is ending `ticket`: the page holding it hears why, CallKit is told, and everything is let go.
    private func release(_ ticket: CallTicket, _ reason: CallEndReason, fromEndAction: Bool = false) {
        if held == ticket { push(CallPatch.ended(reason, for: ticket), to: ticket.companyId) }
        if usesCallKit, !fromEndAction {
            if reason == .replaced { replacedDeactivationDeadline = ContinuousClock.now + .seconds(2) }
            provider?.reportCall(with: ticket.uuid, endedAt: Date(), reason: reason == .left || reason == .replaced || reason.byServer ? .remoteEnded : .failed)
        }
        tickets.cancel(ticket)
        releasing = Task { @MainActor [weak self] in await self?.finish(ticket) }
    }

    private func finish(_ ticket: CallTicket) async {
        connectTimer?.cancel()
        connectTimer = nil
        watchLevels(false)
        let room = self.room
        self.room = nil
        roomTicket = nil
        await room?.disconnect()
        activityKeeper?.cancel()
        activityKeeper = nil
        if let activity {
            await activity.end(nil, dismissalPolicy: .immediate)
            self.activity = nil
        }
        if audioConfigured {
            if !usesCallKit, machine.audioActive {
                try? AudioManager.shared.setEngineAvailability(.none)
                try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
                machine.handle(.audioDeactivated)
            }
            AudioManager.shared.isMicrophoneMuted = false
        }
        needsStatePush = false
        lastLevelsZero = false
        if audioTicket == ticket { audioTicket = nil }
        if machine.endReason != .replaced || tickets.current == nil { replacedDeactivationDeadline = nil }
        screenTrack = nil
        screenSharer = nil
        if AppModel.shared.sheet == .screenShare { AppModel.shared.sheet = nil }
        machine.handle(.released)
        if held == ticket { held = nil }
        usesCallKit = false
        AppModel.shared.callReleased(ticket.companyId)
    }

    private func configureAudioSession() {
        let session = AVAudioSession.sharedInstance()
        // A2DP is output only, so voice chat never routes to it; asking for it beside HFP can make the category fail.
        try? session.setCategory(.playAndRecord, mode: .voiceChat, options: [.allowBluetoothHFP])
    }

    private func audioActivated() {
        audioTicket = machine.ticket
        machine.handle(.audioActivated)
        try? AudioManager.shared.setEngineAvailability(.default)
    }

    private func resetRoomState() {
        people = CallPeople(others: [], voice: nil, mutedIds: [])
        speaking = []
        caption = nil
        screenTrack = nil
        screenSharer = nil
        lastLevelsZero = false
        needsStatePush = false
    }

    // MARK: To the page

    private func statePatch() -> [String: Any] {
        CallPatch.state(machine, people: people, speaking: speaking, caption: caption, screen: screenSharer)
    }

    /// The state of `ticket`'s call, while it is the machine's. Deferred while the page is backgrounded or hidden
    /// so speaker/caption updates never wake an off-screen WebContent process on Lock Screen audio calls.
    private func pushState(_ ticket: CallTicket) {
        guard machine.ticket == ticket else { return }
        guard isPageVisible(for: ticket.companyId) else {
            needsStatePush = true
            return
        }
        needsStatePush = false
        push(statePatch(), to: ticket.companyId)
    }

    /// Only the call's own company's page hears about the call.
    private func push(_ payload: [String: Any], to companyId: String) {
        AppModel.shared.pool.session(companyId)?.push("calls", payload)
    }

    private func sendLevels() {
        guard let room, let ticket = ticket(of: room) else { return }
        let foreground = isPageVisible(for: ticket.companyId)
        guard throttle.allow(at: Date().timeIntervalSince1970, watching: watchingLevels, foreground: foreground) else { return }
        var levels: [String: Double] = [:]
        var anyNonZero = false
        if let id = room.localParticipant.identity?.stringValue {
            let level = Double(room.localParticipant.audioLevel)
            levels[id] = level
            if level > 0 { anyNonZero = true }
        }
        for p in room.remoteParticipants.values {
            if let id = p.identity?.stringValue {
                let level = Double(p.audioLevel)
                levels[id] = level
                if level > 0 { anyNonZero = true }
            }
        }
        if !anyNonZero {
            if lastLevelsZero { return }
            lastLevelsZero = true
        } else {
            lastLevelsZero = false
        }
        push(CallPatch.levels(levels, for: ticket), to: ticket.companyId)
    }

    // MARK: Live Activity

    private func startActivity() {
        guard activity == nil, ActivityAuthorizationInfo().areActivitiesEnabled else { return }
        let state = CallActivityAttributes.ContentState(startedAt: Date(), muted: machine.muted)
        activity = try? Activity.request(attributes: CallActivityAttributes(), content: .init(state: state, staleDate: Self.staleDate()), pushType: nil)
        guard activity != nil else { return }
        activityKeeper?.cancel()
        activityKeeper = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: Self.activityRefresh)
                guard !Task.isCancelled, let self else { return }
                self.updateActivity()
            }
        }
    }

    private func updateActivity() {
        guard let activity else { return }
        let started = machine.startedAt.map { Date(timeIntervalSince1970: $0) }
        let state = CallActivityAttributes.ContentState(startedAt: started, muted: machine.muted)
        Task { await activity.update(.init(state: state, staleDate: Self.staleDate())) }
    }

    private static func staleDate() -> Date { Date().addingTimeInterval(activityStaleAfter) }
}

extension CallManager: CXProviderDelegate {
    nonisolated func providerDidReset(_ provider: CXProvider) {
        Task { @MainActor in
            if let ticket = self.machine.ticket { await self.end(.lost, for: ticket, fromEndAction: true) }
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXStartCallAction) {
        // Fulfilled at once: connecting never waits for didActivate. Only the call now joining starts.
        MainActor.assumeIsolated {
            guard let ticket = self.machine.ticket, ticket.uuid == action.callUUID, self.tickets.isCurrent(ticket) else {
                action.fail()
                return
            }
            self.configureAudioSession()
            provider.reportOutgoingCall(with: action.callUUID, startedConnectingAt: Date())
            action.fulfill()
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXSetMutedCallAction) {
        // Fulfilled once the microphone did it; an action for another call (an older one) changes nothing.
        MainActor.assumeIsolated {
            guard let ticket = self.machine.ticket, ticket.uuid == action.callUUID, self.machine.phase != .ending else {
                action.fail()
                return
            }
            let asked = action.isMuted
            Task { @MainActor in
                let applied = await self.applyMute(asked, for: ticket)
                if applied.muted == asked { action.fulfill() } else { action.fail() }
            }
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
        MainActor.assumeIsolated {
            if let ticket = self.machine.ticket, ticket.uuid == action.callUUID {
                Task { @MainActor in await self.end(.left, for: ticket, fromEndAction: true) }
            }
            action.fulfill()
        }
    }

    nonisolated func provider(_ provider: CXProvider, didActivate audioSession: AVAudioSession) {
        MainActor.assumeIsolated { self.audioActivated() }
    }

    nonisolated func provider(_ provider: CXProvider, didDeactivate audioSession: AVAudioSession) {
        MainActor.assumeIsolated {
            // Only skip deactivation when a replaced CallKit call's late deactivation arrives briefly after the new call
            // already received audio. Real system interruptions (Siri, alarms, phone calls) must deactivate the engine.
            if let deadline = self.replacedDeactivationDeadline, ContinuousClock.now <= deadline,
               let ticket = self.machine.ticket, ticket == self.audioTicket, self.machine.phase != .ending
            {
                self.replacedDeactivationDeadline = nil
                return
            }
            self.replacedDeactivationDeadline = nil
            self.audioTicket = nil
            try? AudioManager.shared.setEngineAvailability(.none)
            self.machine.handle(.audioDeactivated)
        }
    }
}

extension CallManager: AVRoutePickerViewDelegate {
    nonisolated func routePickerViewDidEndPresentingRoutes(_ routePickerView: AVRoutePickerView) {
        MainActor.assumeIsolated {
            guard self.routePicker === routePickerView else { return }
            routePickerView.removeFromSuperview()
            self.routePicker = nil
        }
    }
}

extension CallManager: RoomDelegate {
    /// The call a LiveKit event is about, when it is still the app's: its room, and that room's ticket the machine's.
    private func ticket(of room: Room) -> CallTicket? {
        guard room === self.room, let ticket = roomTicket, machine.ticket == ticket else { return nil }
        return ticket
    }

    nonisolated func room(_ room: Room, didUpdateConnectionState connectionState: ConnectionState, from oldConnectionState: ConnectionState) {
        Task { @MainActor in
            guard let ticket = self.ticket(of: room) else { return }
            switch connectionState {
            case .reconnecting: if self.machine.handle(.networkDropped) { self.pushState(ticket) }
            case .connected: if self.machine.handle(.reconnected) { self.pushState(ticket) }
            default: break
            }
        }
    }

    nonisolated func room(_ room: Room, didDisconnectWithError error: LiveKitError?) {
        let code = error?.type.rawValue
        Task { @MainActor in
            guard let ticket = self.ticket(of: room), self.machine.phase == .active || self.machine.phase == .reconnecting else { return }
            // The room closed, the same person joined elsewhere, a removal, or a connection that could not come back:
            // the call ends here, with no new token asked of the page.
            await self.end(CallEndReason.fromLiveKit(errorCode: code), for: ticket)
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
            guard let ticket = self.ticket(of: room) else { return }
            self.speaking = ids
            self.pushState(ticket)
        }
    }

    nonisolated func room(_ room: Room, participant: Participant, trackPublication: TrackPublication, didUpdateIsMuted isMuted: Bool) {
        Task { @MainActor in self.refreshParticipants(room) }
    }

    nonisolated func room(_ room: Room, participant: RemoteParticipant, didPublishTrack publication: RemoteTrackPublication) {
        Task { @MainActor in self.refreshParticipants(room) }
    }

    nonisolated func room(_ room: Room, participant: RemoteParticipant, didUnpublishTrack publication: RemoteTrackPublication) {
        Task { @MainActor in self.refreshParticipants(room) }
    }

    nonisolated func room(_ room: Room, participant: Participant, trackPublication: TrackPublication,
                          didReceiveTranscriptionSegments segments: [TranscriptionSegment])
    {
        guard let text = segments.last?.text, !text.isEmpty else { return }
        let who = participant.identity?.stringValue ?? ""
        Task { @MainActor in
            guard let ticket = self.ticket(of: room) else { return }
            self.caption = ["who": who, "text": String(text.suffix(500))]
            self.pushState(ticket)
        }
    }

    nonisolated func room(_ room: Room, participant: RemoteParticipant, didSubscribeTrack publication: RemoteTrackPublication) {
        guard publication.source == .screenShareVideo, let track = publication.track as? VideoTrack else { return }
        let who = participant.identity?.stringValue
        Task { @MainActor in
            guard let ticket = self.ticket(of: room) else { return }
            self.screenTrack = track
            self.screenSharer = who
            self.pushState(ticket)
        }
    }

    nonisolated func room(_ room: Room, participant: RemoteParticipant, didUnsubscribeTrack publication: RemoteTrackPublication) {
        guard publication.source == .screenShareVideo else { return }
        let unsubscribed = publication.track as? VideoTrack
        let who = participant.identity?.stringValue
        Task { @MainActor in
            guard let ticket = self.ticket(of: room) else { return }
            if let current = self.screenTrack {
                if let unsubscribed, unsubscribed !== current { return }
                if unsubscribed == nil, let who, let sharer = self.screenSharer, who != sharer { return }
            }
            self.screenTrack = nil
            self.screenSharer = nil
            if AppModel.shared.sheet == .screenShare { AppModel.shared.sheet = nil }
            self.pushState(ticket)
        }
    }

    /// Who is in the room, as session.ts people() reads it: Tico's recorder is the call's voice, not one of the others.
    private func refreshParticipants(_ room: Room) {
        guard let ticket = ticket(of: room) else { return }
        people = CallPeople.split(room.remoteParticipants.values.compactMap { p in
            p.identity.map { (identity: $0.stringValue, microphoneOn: p.isMicrophoneEnabled()) }
        })
        pushState(ticket)
    }
}
