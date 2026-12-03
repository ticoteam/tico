import SwiftUI
import TicoCore

/// The Cloud portal's picks, confirmed before anything is added. The list is only a list: each company still signs
/// in with its own one-time code, the first now and the others when first opened.
struct CloudPicksConfirmSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let picks: Picks
    @State private var adding = false

    var body: some View {
        NavigationStack {
            List {
                Section {
                    ForEach(picks.servers, id: \.self) { server in
                        Label(Address.hostOf(server), systemImage: "building.2")
                    }
                } footer: {
                    Text("Tico signs in to the first one now. The others sign in the first time you open them.")
                }
            }
            .navigationTitle(picks.servers.count == 1 ? "Add 1 company?" : "Add \(picks.servers.count) companies?")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button(adding ? "Adding…" : "Add") {
                        adding = true
                        Task {
                            dismiss()
                            await app.signIn.addPicks(picks)
                        }
                    }
                    .disabled(adding)
                }
            }
        }
        .presentationDetents([.medium, .large])
    }
}
