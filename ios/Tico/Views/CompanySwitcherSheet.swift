import SwiftUI
import TicoCore

/// The native list of companies. It shows when a launcher names a company that is gone, from the Quick Action, and on
/// a server without the bridge; a bridged page uses its own company menu.
struct CompanySwitcherSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            List {
                Section {
                    ForEach(app.store.companies) { company in
                        Button {
                            dismiss()
                            app.show(company.id, url: nil)
                        } label: {
                            HStack(spacing: 12) {
                                CompanyMark(name: company.name)
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(Companies.displayName(company.name)).foregroundStyle(.primary)
                                    if company.signedOut {
                                        Text("Needs sign-in").font(.caption).foregroundStyle(.secondary)
                                    }
                                }
                                Spacer()
                                if company.id == app.pool.activeId {
                                    Image(systemName: "checkmark").foregroundStyle(.tint)
                                }
                            }
                        }
                        .swipeActions {
                            Button("Remove", role: .destructive) { app.requestRemove(company.id) }
                        }
                        .contextMenu {
                            Button("Add to Home Screen", systemImage: "plus.square.on.square") { app.sheet = .pinToHome(companyId: company.id) }
                            Button("Remove", systemImage: "trash", role: .destructive) { app.requestRemove(company.id) }
                        }
                    }
                }
                Section {
                    Button {
                        app.sheet = .add(prefill: nil)
                    } label: {
                        Label("Add company", systemImage: "plus")
                    }
                }
            }
            .removalAlert(shown: true)
            .navigationTitle("Companies")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } }
            }
        }
        .presentationDetents([.medium, .large])
    }
}

/// The confirmation before a company and everything stored for it goes (the bridge's `companies.remove` asks too).
struct RemovalAlert: ViewModifier {
    @Environment(AppModel.self) private var app
    let shown: Bool

    func body(content: Content) -> some View {
        content.alert("Remove \(Companies.displayName(app.pendingRemoval?.name ?? ""))?", isPresented: binding, presenting: app.pendingRemoval) { company in
            Button("Remove", role: .destructive) { Task { await app.remove(company.id) } }
            Button("Cancel", role: .cancel) {}
        } message: { _ in
            Text("Tico signs you out of this company on this iPhone and deletes what it stored for it. Any call in it ends.")
        }
    }

    private var binding: Binding<Bool> {
        Binding(get: { shown && app.pendingRemoval != nil }, set: { if !$0 { app.pendingRemoval = nil } })
    }
}

extension View {
    func removalAlert(shown: Bool) -> some View { modifier(RemovalAlert(shown: shown)) }
}

/// A company's mark: its initial on a quiet tile, the same the widgets draw.
struct CompanyMark: View {
    let name: String
    var size: CGFloat = 36

    var body: some View {
        Text(AppGroupSnapshot.initial(of: Companies.displayName(name)))
            .font(.system(size: size * 0.45, weight: .semibold, design: .rounded))
            .foregroundStyle(.white)
            .frame(width: size, height: size)
            .background(Color(red: 0.11, green: 0.16, blue: 0.15), in: RoundedRectangle(cornerRadius: size * 0.28, style: .continuous))
            .accessibilityHidden(true)
    }
}
