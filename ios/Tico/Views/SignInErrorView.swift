import SwiftUI
import TicoCore

/// What the sign-in sheet came back with when it did not sign in: not on the company's list, the provider down, or
/// no confirmed session within 15 seconds. "Use another account" asks the provider to choose again.
struct SignInErrorView: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let companyId: String
    let kind: SignInErrorKind
    let rejectedEmail: String?

    private var name: String { Companies.displayName(app.store.company(companyId)?.name ?? "") }
    private var email: String { rejectedEmail ?? app.store.company(companyId)?.email ?? "" }

    var body: some View {
        // Four buttons and larger text are taller than half a small iPhone: the sheet scrolls and can be pulled up.
        ScrollView {
            VStack(spacing: 16) {
                Image(systemName: kind == .notOnRoster ? "person.crop.circle.badge.xmark" : "exclamationmark.circle")
                    .font(.system(size: 44))
                    .foregroundStyle(.secondary)
                Text(title).font(.title2.bold()).multilineTextAlignment(.center)
                Text(detail).foregroundStyle(.secondary).multilineTextAlignment(.center)
                VStack(spacing: 10) {
                    if kind == .notOnRoster {
                        Button { retry(prompt: "select_account") } label: { Text("Use another account").frame(maxWidth: .infinity) }
                            .buttonStyle(.borderedProminent)
                        Button { retry(prompt: nil) } label: { Text("Try again").frame(maxWidth: .infinity) }
                            .buttonStyle(.bordered)
                    } else {
                        Button { retry(prompt: nil) } label: { Text("Try again").frame(maxWidth: .infinity) }
                            .buttonStyle(.borderedProminent)
                        Button { retry(prompt: "select_account") } label: { Text("Use another account").frame(maxWidth: .infinity) }
                            .buttonStyle(.bordered)
                    }
                    Button { retry(prompt: "login") } label: { Text("Private sign-in").frame(maxWidth: .infinity) }
                        .buttonStyle(.borderless)
                        .font(.footnote)
                    Button("Not now") { dismiss() }
                }
                .controlSize(.large)
                .padding(.top, 8)
            }
            .padding(24)
        }
        .scrollBounceBehavior(.basedOnSize)
        .presentationDetents([.medium, .large])
    }

    private var title: String {
        switch kind {
        case .notOnRoster: "You're not on \(name)'s list"
        case .unavailable: "Sign-in is unavailable"
        case .failed: "Couldn't finish signing in"
        }
    }

    private var detail: String {
        switch kind {
        case .notOnRoster:
            (email.isEmpty ? "" : "Signed in as \(email). ") + "Ask an owner to add you, or use your work account."
        case .unavailable:
            "\(name)'s sign-in provider can't be reached right now. Try again in a moment."
        case .failed:
            "\(name) didn't confirm the sign-in. Nothing was kept; try again."
        }
    }

    private func retry(prompt: String?) {
        app.pendingSignInRetry = (companyId, prompt)
        dismiss()
    }
}
