import SwiftUI

/// Why a company has no page to show.
enum PageFailure: Equatable {
    /// The server did not answer, or answered with an error; the text says which.
    case unreachable(String)
    /// The person closed the sign-in sheet before any page had loaded.
    case signInCancelled
    /// iOS kept ending the page.
    case stopped
}

/// A company's page could not show: say why plainly over the page's own color, never a white screen.
struct UnreachableView: View {
    let name: String
    let failure: PageFailure
    let retry: () -> Void
    let switchCompany: () -> Void

    var body: some View {
        ContentUnavailableView {
            switch failure {
            case .unreachable: Label("Can't reach \(name)", systemImage: "wifi.exclamationmark")
            case .signInCancelled: Label("Sign in to \(name)", systemImage: "person.crop.circle")
            case .stopped: Label("\(name) stopped working", systemImage: "exclamationmark.triangle")
            }
        } description: {
            switch failure {
            case let .unreachable(message): Text(message)
            case .signInCancelled: Text("Sign-in was cancelled.")
            case .stopped: Text("Its page kept closing on this iPhone.")
            }
        } actions: {
            Button(failure == .signInCancelled ? "Sign in" : "Try again", action: retry).buttonStyle(.borderedProminent)
            Button("Switch company", action: switchCompany)
        }
        .background(Color(uiColor: .systemBackground))
    }
}
