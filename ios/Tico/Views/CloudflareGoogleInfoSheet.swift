import SwiftUI
import TicoCore

/// A server whose sign-in goes to Google inside the app's web view (Cloudflare Access with Google, or a server without
/// native sign-in): Google refuses sign-in in apps, so say what works instead of showing its 403 page.
struct CloudflareGoogleInfoSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let companyId: String

    private var name: String { Companies.displayName(app.store.company(companyId)?.name ?? "") }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    Label("Google sign-in isn't available here", systemImage: "lock.trianglebadge.exclamationmark")
                        .font(.title3.bold())
                    Text("Google doesn't allow signing in from inside an app's web view, and \(name)'s server sends sign-in there.")
                    Text("What works:").font(.headline)
                    VStack(alignment: .leading, spacing: 8) {
                        Label("Ask \(name)'s admin to update the server. Newer Tico servers sign in with the system sheet, which Google allows.", systemImage: "arrow.up.circle")
                        Label("If the server offers it, sign in with an email code instead.", systemImage: "envelope")
                    }
                    .foregroundStyle(.secondary)
                }
                .padding(24)
            }
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) { Button("OK") { dismiss() } }
            }
        }
        .presentationDetents([.medium, .large])
    }
}
