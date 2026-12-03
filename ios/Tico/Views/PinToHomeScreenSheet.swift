import AppIntents
import SwiftUI
import TicoCore

/// A company on the Home Screen as its own 1×1 icon: a Shortcut that runs Open Company, added from the Shortcuts app.
/// The 4×2 and 2×2 widgets are the no-setup alternative.
struct PinToHomeScreenSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let companyId: String

    private var name: String { Companies.displayName(app.store.company(companyId)?.name ?? "") }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    HStack(spacing: 12) {
                        CompanyMark(name: app.store.company(companyId)?.name ?? "", size: 48)
                        Text(name).font(.headline)
                    }
                }
                Section("As its own icon") {
                    Label("Open Shortcuts and add a new shortcut.", systemImage: "1.circle")
                    Label("Choose the Tico action Open Company, then \(name).", systemImage: "2.circle")
                    Label("Tap Share, then Add to Home Screen.", systemImage: "3.circle")
                    ShortcutsLink()
                        .shortcutsLinkStyle(.automaticOutline)
                        .frame(maxWidth: .infinity)
                        .listRowBackground(Color.clear)
                }
                Section("Or as a widget") {
                    Text("Touch and hold the Home Screen, tap Edit, then Add Widget and choose Tico. The small widget opens one company; the wide one, up to four.")
                        .foregroundStyle(.secondary)
                }
            }
            .navigationTitle("Add to Home Screen")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } }
            }
        }
    }
}
