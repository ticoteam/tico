import SwiftUI

/// The call goes on while another company is on screen: a small pill takes you back to it.
struct ReturnToCallPill: View {
    let name: String
    let startedAt: Double?
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                Image(systemName: "phone.fill").font(.footnote)
                Text("Return to call in \(name)").font(.subheadline.weight(.semibold)).lineLimit(1)
                if let startedAt {
                    Text(Date(timeIntervalSince1970: startedAt), style: .timer)
                        .font(.subheadline.monospacedDigit())
                        .frame(minWidth: 40)
                }
            }
            .foregroundStyle(.white)
            .padding(.horizontal, 14)
            .padding(.vertical, 8)
            .background(Color.green.gradient, in: Capsule())
            .shadow(color: .black.opacity(0.15), radius: 6, y: 2)
        }
        .accessibilityHint("Shows the company with the call")
    }
}
