import SwiftUI
import TicoCore

/// Add company: Tico Cloud's sign-in (the portal lists the person's companies) or a server's address, checked as a
/// Tico server before anything is added. A link from elsewhere arrives prefilled and still needs the person's tap.
struct AddCompanyView: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let welcome: Bool
    @State private var address: String
    @State private var checking = false
    @State private var error: String?
    /// The add being checked: Cancel or leaving the screen cancels it, so it never saves or opens the company.
    @State private var adding: Task<Void, Never>?
    @FocusState private var focused: Bool

    init(prefill: String?, welcome: Bool) {
        self.welcome = welcome
        _address = State(initialValue: prefill ?? "")
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 24) {
                VStack(alignment: .leading, spacing: 8) {
                    Image(systemName: "circle.hexagongrid.fill")
                        .font(.system(size: 44))
                        .foregroundStyle(Color(red: 0.36, green: 0.66, blue: 0.47))
                        .accessibilityHidden(true)
                    Text(welcome ? "Welcome to Tico" : "Add a company")
                        .font(.largeTitle.bold())
                    Text("Your team of people and agents, on your phone. Each company keeps its own sign-in.")
                        .foregroundStyle(.secondary)
                }

                VStack(spacing: 10) {
                    Button {
                        app.signIn.startCloudPicker(switchAccount: false)
                    } label: {
                        Label("Sign in to Tico Cloud", systemImage: "person.crop.circle.badge.checkmark")
                            .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.large)

                    if !welcome {
                        Button {
                            app.signIn.startCloudPicker(switchAccount: true)
                        } label: {
                            Label("Use another Cloud account", systemImage: "person.2.circle")
                                .frame(maxWidth: .infinity)
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.large)
                    }
                }

                VStack(alignment: .leading, spacing: 8) {
                    Text("Or use a server address").font(.headline)
                    TextField("Server address", text: $address, prompt: Text(verbatim: "acme or https://tico.example.com"))
                        .textContentType(.URL)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .submitLabel(.go)
                        .focused($focused)
                        .onSubmit(add)
                        .onChange(of: address) { error = nil }
                        .padding(12)
                        .background(Color(uiColor: .secondarySystemBackground), in: RoundedRectangle(cornerRadius: 10))
                    if let error {
                        Label(error, systemImage: "exclamationmark.triangle.fill")
                            .font(.footnote)
                            .foregroundStyle(.red)
                    }
                    Button(action: add) {
                        HStack {
                            if checking { ProgressView() }
                            Text(checking ? "Checking…" : "Add company")
                        }
                        .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.large)
                    .disabled(checking || address.trimmingCharacters(in: .whitespaces).isEmpty)
                }
            }
            .padding(24)
            .frame(maxWidth: 560)
            .frame(maxWidth: .infinity)
        }
        .scrollDismissesKeyboard(.interactively)
        .onDisappear { adding?.cancel() }
        .background(Color(uiColor: .systemBackground))
        .toolbar {
            if !welcome {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") {
                        adding?.cancel()
                        dismiss()
                    }
                }
            }
        }
    }

    private func add() {
        let raw = address
        guard !checking, !raw.trimmingCharacters(in: .whitespaces).isEmpty else { return }
        checking = true
        error = nil
        adding?.cancel()
        adding = Task {
            let result = await app.addServer(raw)
            checking = false
            adding = nil
            switch result {
            case .cancelled:
                break
            case let .failed(message):
                error = message
            case let .added(company):
                if !welcome { dismiss() }
                app.show(company.id, url: nil)
            }
        }
    }
}
