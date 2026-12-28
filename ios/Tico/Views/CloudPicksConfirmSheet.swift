import SwiftUI
import TicoCore

/// The Cloud portal's picks, confirmed before anything is added. The list is only a list: each company still signs
/// in with its own one-time code, the first now and the others when first opened.
struct CloudPicksConfirmSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let picks: Picks
    @State private var adding = false
    @State private var error: String?

    var body: some View {
        NavigationStack {
            List {
                Section {
                    ForEach(picks.servers, id: \.self) { server in
                        Label(Address.hostOf(server), systemImage: "building.2")
                    }
                } footer: {
                    if let error {
                        Text(error).foregroundStyle(.red)
                    } else {
                        Text("Tico signs in to the first one now. The others sign in the first time you open them.")
                    }
                }
            }
            .navigationTitle(picks.servers.count == 1 ? "Add 1 company?" : "Add \(picks.servers.count) companies?")
            .navigationBarTitleDisplayMode(.inline)
            .interactiveDismissDisabled(adding)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                        .disabled(adding)
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button(adding ? "Adding…" : "Add") {
                        adding = true
                        error = nil
                        Task {
                            let ok = await app.signIn.addPicks(picks) { dismiss() }
                            if !ok {
                                adding = false
                                error = "Could not reach the selected company servers. Check your connection and try again."
                            }
                        }
                    }
                    .disabled(adding)
                }
            }
        }
        .presentationDetents([.medium, .large])
    }
}
