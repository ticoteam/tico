import ActivityKit
import AppIntents
import SwiftUI
import WidgetKit

/// The call on the Lock Screen and in the Dynamic Island. Minimal and generic: "Tico call", a timer, Mute and Hang up.
/// The compact view is the timer alone, beside CallKit's own call indicator.
struct CallLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: CallActivityAttributes.self) { context in
            HStack(spacing: 12) {
                Image(systemName: "phone.fill").foregroundStyle(.green)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Tico call").font(.headline)
                    CallTimer(startedAt: context.state.startedAt, stale: context.isStale, alignment: .leading)
                        .font(.subheadline.monospacedDigit())
                        .foregroundStyle(.secondary)
                }
                Spacer()
                CallButtons(muted: context.state.muted)
            }
            .padding(16)
            .activityBackgroundTint(Color.black.opacity(0.6))
            .activitySystemActionForegroundColor(.white)
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    Label("Tico call", systemImage: "phone.fill").font(.subheadline).foregroundStyle(.green)
                }
                DynamicIslandExpandedRegion(.trailing) {
                    CallTimer(startedAt: context.state.startedAt, stale: context.isStale).font(.subheadline.monospacedDigit())
                }
                DynamicIslandExpandedRegion(.bottom) {
                    CallButtons(muted: context.state.muted)
                }
            } compactLeading: {
                EmptyView()
            } compactTrailing: {
                CallTimer(startedAt: context.state.startedAt, stale: context.isStale)
                    .font(.caption2.monospacedDigit())
                    .frame(maxWidth: 44)
                    .foregroundStyle(.green)
            } minimal: {
                Image(systemName: "phone.fill").foregroundStyle(.green)
            }
        }
    }
}

/// A stale activity is one the app stopped refreshing (it crashed or was killed with the call): no timer runs on.
struct CallTimer: View {
    let startedAt: Date?
    let stale: Bool
    var alignment: TextAlignment = .trailing

    var body: some View {
        if stale {
            Text("Ended")
        } else if let startedAt {
            Text(startedAt, style: .timer).multilineTextAlignment(alignment)
        } else {
            Text("Connecting")
        }
    }
}

struct CallButtons: View {
    let muted: Bool

    var body: some View {
        HStack(spacing: 10) {
            Button(intent: ToggleMuteCallIntent()) {
                Image(systemName: muted ? "mic.slash.fill" : "mic.fill")
                    .frame(width: 36, height: 36)
            }
            .tint(muted ? .orange : .gray)
            .accessibilityLabel(muted ? "Unmute" : "Mute")
            Button(intent: HangUpCallIntent()) {
                Image(systemName: "phone.down.fill")
                    .frame(width: 36, height: 36)
            }
            .tint(.red)
            .accessibilityLabel("Hang up")
        }
        .buttonStyle(.borderedProminent)
        .buttonBorderShape(.circle)
    }
}
